"""Retries with backoff and the dead-letter queue (WP4), against the real dev database.

The functions under test are async, and the app's engine is bound to TestClient's event loop, so
`Harness` gives each test its own engine and runs the coroutines with `asyncio.run`. Every row a
test creates is removed afterwards. Retries are always restricted to the test's own messages
(`only=`), because the dev database is shared.
"""

import asyncio
import json
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import Engine, delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from review_service import dlq
from review_service.config import Settings, settings, sqlalchemy_url
from review_service.consumer import handler
from review_service.consumer.handler import INVITE_DELAY
from review_service.consumer.handler import Outcome as HandlerOutcome
from review_service.consumer.messages import EventCompleted, parse
from review_service.dlq import Outcome
from review_service.models import (
    DeadLetterMessage,
    DeadLetterReason,
    EventStatus,
    MessageRetry,
    ProcessedMessage,
    ReviewableEvent,
)

# In the future, so a consumer running on the same database (`make dev`) never finds these rows
# due and retries them behind the test's back. The tests pass their own clock (`now=`).
T0 = datetime(2100, 1, 1, 12, 0, tzinfo=UTC)
POLICY = dlq.RetryPolicy()  # explicit: the tests must not depend on RETRY_* in the local .env


def message(message_id: UUID, event_id: UUID) -> dict[str, Any]:
    """An EventCompleted message as G2 sends it (see consumer/messages.py)."""
    return {
        "messageId": str(message_id),
        "type": "EventCompleted",
        "occurredAt": "2026-12-10T11:59:00Z",
        "schemaVersion": 1,
        "payload": {
            "eventId": str(event_id),
            "placeId": str(uuid4()),
            "completedAt": "2026-12-10T11:58:00Z",
        },
    }


class Harness:
    def __init__(self, db: Engine) -> None:
        self.db = db
        self.message_ids: set[UUID] = set()
        self.event_ids: set[UUID] = set()
        self.dlq_ids: set[UUID] = set()
        self.engine = create_async_engine(sqlalchemy_url(settings.database_url), poolclass=NullPool)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)

    def new_message(self) -> tuple[UUID, dict[str, Any]]:
        message_id, event_id = uuid4(), uuid4()
        self.message_ids.add(message_id)
        self.event_ids.add(event_id)
        return message_id, message(message_id, event_id)

    def run[T](self, work: Callable[[AsyncSession], Awaitable[T]]) -> T:
        async def go() -> T:
            async with self.sessions() as session:
                result = await work(session)
                await session.commit()
                return result

        return asyncio.run(go())

    def fail(self, message_id: UUID, payload: dict[str, Any], error: str, now: datetime) -> Outcome:
        return self.run(
            lambda s: dlq.record_failure(
                s,
                message_id=message_id,
                type="EventCompleted",
                payload=payload,
                error=error,
                policy=POLICY,
                now=now,
            )
        )

    def retry_due(self, handle: dlq.Handle, now: datetime) -> int:
        return asyncio.run(
            dlq.retry_due(self.sessions, handle, policy=POLICY, now=now, only=self.message_ids)
        )

    def retry(self, message_id: UUID) -> MessageRetry | None:
        with Session(self.db) as session:
            return session.get(MessageRetry, message_id)

    def dead(self, message_id: UUID) -> list[DeadLetterMessage]:
        with Session(self.db) as session:
            query = select(DeadLetterMessage).where(DeadLetterMessage.message_id == message_id)
            return list(session.scalars(query))

    def event(self, event_id: UUID) -> ReviewableEvent | None:
        with Session(self.db) as session:
            return session.get(ReviewableEvent, event_id)

    def cleanup(self) -> None:
        asyncio.run(self.engine.dispose())
        with Session(self.db) as session:
            session.execute(
                delete(MessageRetry).where(MessageRetry.message_id.in_(self.message_ids))
            )
            session.execute(
                delete(ProcessedMessage).where(ProcessedMessage.message_id.in_(self.message_ids))
            )
            session.execute(
                delete(ReviewableEvent).where(ReviewableEvent.event_id.in_(self.event_ids))
            )
            session.execute(
                delete(DeadLetterMessage).where(
                    DeadLetterMessage.message_id.in_(self.message_ids)
                    | DeadLetterMessage.dlq_id.in_(self.dlq_ids)
                )
            )
            session.commit()


@pytest.fixture
def harness(db: Engine) -> Iterator[Harness]:
    harness = Harness(db)
    yield harness
    harness.cleanup()


class Handle:
    """A stand-in for the consumer's handler. Records the messages it was given."""

    def __init__(self, result: object = HandlerOutcome.PROCESSED) -> None:
        self.result = result
        self.error: Exception | None = None
        self.messages: list[dict[str, Any]] = []

    async def __call__(self, body: bytes) -> object:
        self.messages.append(json.loads(body))
        if self.error:
            raise self.error
        return self.result


# ---- Settings ---------------------------------------------------------------------------------


def config(**retry: Any) -> Settings:
    return Settings(database_url="postgresql://x", database_url_unpooled="postgresql://y", **retry)


@pytest.fixture(autouse=True)
def no_retry_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    """The settings tests are about the defaults, whatever RETRY_* the developer has set."""
    for name in ("RETRY_MAX_ATTEMPTS", "RETRY_BASE_DELAY_S", "RETRY_POLL_S"):
        monkeypatch.delenv(name, raising=False)


def test_the_defaults_are_the_ones_in_the_report() -> None:
    assert dlq.policy_from(config()) == dlq.RetryPolicy(
        max_attempts=5, base_delay=timedelta(seconds=30), poll_interval=10.0
    )


def test_the_timing_can_be_changed_for_a_demo() -> None:
    policy = dlq.policy_from(config(retry_max_attempts=3, retry_base_delay_s=2, retry_poll_s=0.5))

    assert policy.max_attempts == 3
    assert [policy.delay(n) for n in (1, 2)] == [timedelta(seconds=2), timedelta(seconds=4)]
    assert policy.poll_interval == 0.5


@pytest.mark.parametrize(
    "bad", [{"retry_max_attempts": 0}, {"retry_base_delay_s": -1}, {"retry_poll_s": 0}]
)
def test_nonsense_timing_is_rejected(bad: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        config(**bad)


def test_the_poison_message_is_valid_but_cannot_be_applied() -> None:
    """`make poison` relies on this: the consumer accepts the message, and the handler cannot
    compute the invitation time of an Event that ended at the very end of year 9999."""
    body = dlq.json.dumps(
        {
            "messageId": str(uuid4()),
            "type": "EventCompleted",
            "schemaVersion": 1,
            "occurredAt": "2026-12-10T12:00:00.000Z",
            "payload": {
                "eventId": str(uuid4()),
                "placeId": str(uuid4()),
                "completedAt": "9999-12-31T23:59:59.000Z",
            },
        }
    ).encode()

    message = parse(body)

    assert isinstance(message, EventCompleted)
    with pytest.raises(OverflowError):
        message.payload.completed_at + INVITE_DELAY


# ---- Recording failures -----------------------------------------------------------------------


def test_backoff_doubles_after_each_attempt() -> None:
    assert [POLICY.delay(n) for n in (1, 2, 3, 4)] == [
        timedelta(seconds=30),
        timedelta(minutes=1),
        timedelta(minutes=2),
        timedelta(minutes=4),
    ]


def test_first_failure_is_kept_for_a_retry(harness: Harness) -> None:
    message_id, payload = harness.new_message()

    outcome = harness.fail(message_id, payload, "database down", T0)

    assert outcome is Outcome.RETRYING
    retry = harness.retry(message_id)
    assert retry is not None
    assert (retry.type, retry.payload, retry.attempts) == ("EventCompleted", payload, 1)
    assert retry.last_error == "database down"
    assert retry.first_failed_at == retry.last_failed_at == T0


def test_further_failures_count_attempts(harness: Harness) -> None:
    message_id, payload = harness.new_message()

    harness.fail(message_id, payload, "first", T0)
    harness.fail(message_id, payload, "second", T0 + timedelta(minutes=1))
    outcome = harness.fail(message_id, payload, "third", T0 + timedelta(minutes=3))

    assert outcome is Outcome.RETRYING
    retry = harness.retry(message_id)
    assert retry is not None
    assert retry.attempts == 3
    assert retry.last_error == "third"
    assert retry.first_failed_at == T0
    assert retry.last_failed_at == T0 + timedelta(minutes=3)


def test_fifth_failure_moves_the_message_to_the_dead_letter_queue(harness: Harness) -> None:
    message_id, payload = harness.new_message()

    outcomes = [
        harness.fail(message_id, payload, f"error {n}", T0 + timedelta(minutes=n))
        for n in range(1, 6)
    ]

    assert outcomes == [Outcome.RETRYING] * 4 + [Outcome.DEAD_LETTERED]
    assert harness.retry(message_id) is None
    [dead] = harness.dead(message_id)
    assert dead.reason is DeadLetterReason.MAX_RETRIES
    assert dead.attempts == 5
    assert dead.last_error == "error 5"
    assert dead.dead_at == T0 + timedelta(minutes=5)
    assert dead.resolved_at is None
    assert json.loads(dead.payload) == payload
    assert dead.type == "EventCompleted"


def test_invalid_message_goes_straight_to_the_dead_letter_queue(harness: Harness) -> None:
    raw = '{"messageId": "not closed'

    entry = harness.run(
        lambda s: dlq.dead_letter_invalid(s, raw=raw, error="Malformed JSON", now=T0)
    )
    harness.dlq_ids.add(entry.dlq_id)

    with Session(harness.db) as session:
        stored = session.get(DeadLetterMessage, entry.dlq_id)
    assert stored is not None
    assert stored.reason is DeadLetterReason.INVALID
    assert stored.payload == raw
    assert (stored.message_id, stored.type, stored.attempts) == (None, None, 0)
    assert stored.last_error == "Malformed JSON"


# ---- The consumer's failure hook --------------------------------------------------------------


def capture(harness: Harness, body: bytes, error: Exception) -> Outcome:
    return asyncio.run(dlq.capture_failure(body, error, harness.sessions, policy=POLICY))


def test_a_failed_message_is_stored_as_received(harness: Harness) -> None:
    message_id, payload = harness.new_message()

    outcome = capture(harness, json.dumps(payload).encode(), ConnectionError("db down"))

    assert outcome is Outcome.RETRYING
    retry = harness.retry(message_id)
    assert retry is not None
    assert (retry.type, retry.payload, retry.attempts) == ("EventCompleted", payload, 1)
    assert retry.last_error == "ConnectionError: db down"


def test_a_failed_message_that_cannot_be_read_is_dead_lettered(harness: Harness) -> None:
    raw = b"\xff\xfe not json"
    marker = f"unreadable-{uuid4()}"  # nothing else in the shared table has this error

    outcome = capture(harness, raw, RuntimeError(marker))

    assert outcome is Outcome.DEAD_LETTERED
    with Session(harness.db) as session:
        error = f"RuntimeError: {marker}"
        [dead] = session.scalars(
            select(DeadLetterMessage).where(DeadLetterMessage.last_error == error)
        )
    harness.dlq_ids.add(dead.dlq_id)
    assert dead.reason is DeadLetterReason.INVALID
    assert dead.message_id is None
    assert dead.attempts == 0


# ---- Retrying ---------------------------------------------------------------------------------


def test_only_messages_past_their_backoff_are_retried(harness: Harness) -> None:
    old_id, old = harness.new_message()
    recent_id, recent = harness.new_message()
    harness.fail(old_id, old, "boom", T0)
    harness.fail(recent_id, recent, "boom", T0 + timedelta(seconds=20))
    handle = Handle()

    attempted = harness.retry_due(handle, now=T0 + timedelta(seconds=40))

    assert attempted == 1
    assert handle.messages == [old]
    assert harness.retry(old_id) is None  # it worked, so it is done
    assert harness.retry(recent_id) is not None  # 20 s of its 30 s have passed


def test_backoff_grows_with_each_attempt(harness: Harness) -> None:
    message_id, payload = harness.new_message()
    harness.fail(message_id, payload, "one", T0)
    harness.fail(message_id, payload, "two", T0 + timedelta(minutes=1))  # now waits 60 s
    handle = Handle()

    harness.retry_due(handle, now=T0 + timedelta(minutes=1, seconds=59))
    assert handle.messages == []
    harness.retry_due(handle, now=T0 + timedelta(minutes=2))
    assert handle.messages == [payload]


def test_failed_retry_counts_an_attempt(harness: Harness) -> None:
    message_id, payload = harness.new_message()
    harness.fail(message_id, payload, "boom", T0)
    later = T0 + timedelta(minutes=1)
    handle = Handle()
    handle.error = ValueError("still broken")

    before = datetime.now(UTC)
    harness.retry_due(handle, now=later)

    retry = harness.retry(message_id)
    assert retry is not None
    assert retry.attempts == 2
    assert retry.last_error == "ValueError: still broken"
    # Stamped when it failed, not with the `now` the batch started at (a slow handler would
    # otherwise make the next retry come too early).
    assert before <= retry.last_failed_at <= datetime.now(UTC)


def test_one_message_whose_bookkeeping_fails_does_not_stop_the_others(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    broken_id, broken = harness.new_message()
    fine_id, fine = harness.new_message()
    for message_id, payload in ((broken_id, broken), (fine_id, fine)):
        harness.fail(message_id, payload, "boom", T0)
    real = dlq._retry_one

    async def flaky(sessions: Any, handle: Any, message_id: UUID, *rest: Any) -> None:
        if message_id == broken_id:
            raise ConnectionError("the database went away")
        await real(sessions, handle, message_id, *rest)

    monkeypatch.setattr(dlq, "_retry_one", flaky)
    handle = Handle()

    attempted = harness.retry_due(handle, now=T0 + timedelta(minutes=1))

    assert attempted == 2
    assert [m["messageId"] for m in handle.messages] == [str(fine_id)]
    assert harness.retry(fine_id) is None  # it succeeded and was removed
    assert harness.retry(broken_id) is not None  # still there for the next poll


def test_a_poll_takes_at_most_one_batch_oldest_first(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dlq, "BATCH_SIZE", 1)
    older_id, older = harness.new_message()
    newer_id, newer = harness.new_message()
    harness.fail(older_id, older, "boom", T0)
    harness.fail(newer_id, newer, "boom", T0 + timedelta(seconds=5))
    handle = Handle()

    attempted = harness.retry_due(handle, now=T0 + timedelta(minutes=1))

    assert attempted == 1
    assert [m["messageId"] for m in handle.messages] == [str(older_id)]
    assert harness.retry(newer_id) is not None  # waits for the next poll


def test_a_message_the_handler_ignores_counts_as_a_failure(harness: Harness) -> None:
    message_id, payload = harness.new_message()
    harness.fail(message_id, payload, "boom", T0)

    harness.retry_due(Handle(HandlerOutcome.IGNORED), now=T0 + timedelta(minutes=1))

    retry = harness.retry(message_id)
    assert retry is not None
    assert retry.attempts == 2
    assert "ignored" in (retry.last_error or "")


def test_a_message_already_processed_is_done(harness: Harness) -> None:
    message_id, payload = harness.new_message()
    harness.fail(message_id, payload, "boom", T0)

    harness.retry_due(Handle(HandlerOutcome.DUPLICATE), now=T0 + timedelta(minutes=1))

    assert harness.retry(message_id) is None
    assert harness.dead(message_id) == []


def test_retries_end_in_the_dead_letter_queue(harness: Harness) -> None:
    message_id, payload = harness.new_message()
    for n in range(4):
        harness.fail(message_id, payload, f"error {n + 1}", T0 + timedelta(minutes=n))
    handle = Handle()
    handle.error = RuntimeError("never works")

    harness.retry_due(handle, now=T0 + timedelta(hours=1))

    assert harness.retry(message_id) is None
    [dead] = harness.dead(message_id)
    assert dead.reason is DeadLetterReason.MAX_RETRIES
    assert dead.attempts == 5
    assert dead.last_error == "RuntimeError: never works"


def test_the_real_handler_applies_a_retried_message(harness: Harness) -> None:
    """End to end with WP3's handler: a message that failed once (say the database was down) is
    applied by the retry, and the retry disappears."""
    message_id, payload = harness.new_message()
    event_id = UUID(payload["payload"]["eventId"])
    harness.fail(message_id, payload, "database was down", T0)

    real_handle = partial(handler.handle, sessionmaker=harness.sessions)
    harness.retry_due(real_handle, now=T0 + timedelta(minutes=1))

    assert harness.retry(message_id) is None
    event = harness.event(event_id)
    assert event is not None
    assert event.status is EventStatus.ENDED


# ---- The retry loop ---------------------------------------------------------------------------


def test_retry_loop_keeps_retrying(monkeypatch: pytest.MonkeyPatch) -> None:
    runs = 0

    async def fake_retry_due(*_: Any, **__: Any) -> int:
        nonlocal runs
        runs += 1
        return 0

    monkeypatch.setattr(dlq, "retry_due", fake_retry_due)

    async def go() -> None:
        loop = asyncio.create_task(
            dlq.run_retry_loop(None, Handle(), dlq.RetryPolicy(poll_interval=0.01))  # type: ignore[arg-type]
        )
        await asyncio.sleep(0.1)
        loop.cancel()
        with pytest.raises(asyncio.CancelledError):
            await loop

    asyncio.run(go())
    assert runs > 2


def test_retry_loop_survives_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    async def flaky_retry_due(*_: Any, **__: Any) -> int:
        nonlocal calls
        calls += 1
        raise ConnectionError("database restarting")

    monkeypatch.setattr(dlq, "retry_due", flaky_retry_due)

    async def go() -> None:
        loop = asyncio.create_task(
            dlq.run_retry_loop(None, Handle(), dlq.RetryPolicy(poll_interval=0.01))  # type: ignore[arg-type]
        )
        await asyncio.sleep(0.1)
        assert not loop.done()
        loop.cancel()
        with pytest.raises(asyncio.CancelledError):
            await loop

    asyncio.run(go())
    assert calls > 1
