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
from sqlalchemy import Engine, delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from review_service import dlq, routing
from review_service.config import Settings, settings, sqlalchemy_url
from review_service.consumer import handler
from review_service.consumer.handler import INVITE_DELAY
from review_service.consumer.handler import Outcome as HandlerOutcome
from review_service.consumer.messages import EventCompleted, parse
from review_service.dlq import Outcome
from review_service.models import (
    DeadLetterMessage,
    DeadLetterReason,
    DeadLetterResolution,
    EventStatus,
    MessageRetry,
    ProcessedMessage,
    ReviewableEvent,
    TicketHolder,
    TicketStatus,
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
        self.ticket_event_ids: set[UUID] = set()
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

    def tickets(self, event_id: UUID) -> list[TicketHolder]:
        with Session(self.db) as session:
            query = select(TicketHolder).where(TicketHolder.event_id == event_id)
            return list(session.scalars(query))

    def event(self, event_id: UUID) -> ReviewableEvent | None:
        with Session(self.db) as session:
            return session.get(ReviewableEvent, event_id)

    def cleanup(self) -> None:
        asyncio.run(self.engine.dispose())
        with Session(self.db) as session:
            session.execute(
                delete(TicketHolder).where(TicketHolder.event_id.in_(self.ticket_event_ids))
            )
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


def test_a_failed_message_that_cannot_be_read_is_logged_and_dropped(
    harness: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    raw = b"\xff\xfe not json"
    with Session(harness.db) as session:
        retries_before = session.scalar(select(func.count()).select_from(MessageRetry))

    outcome = capture(harness, raw, RuntimeError("boom"))

    assert outcome is Outcome.DROPPED  # nothing to retry: it would fail the same way every time
    assert "Dropping a message that is not valid (RuntimeError: boom)" in caplog.text
    with Session(harness.db) as session:
        assert session.scalar(select(func.count()).select_from(MessageRetry)) == retries_before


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


# ---- G3's messages ----------------------------------------------------------------------------


def ticket_message(
    harness: Harness,
    type_: str = "TicketsIssued",
    *,
    event_id: UUID | None = None,
    ticket_id: UUID | None = None,
) -> tuple[UUID, UUID, bytes]:
    """A message as G3 sends it (see ticket_holders/messages.py): its id, its Event and its body."""
    message_id, event_id, ticket_id = uuid4(), event_id or uuid4(), ticket_id or uuid4()
    harness.message_ids.add(message_id)
    harness.ticket_event_ids.add(event_id)
    payload: dict[str, Any] = {
        "eventId": str(event_id),
        "holderUserId": str(uuid4()),
        "tickets": [{"ticketId": str(ticket_id)}],
    }
    if type_ == "TicketsCancelled":
        payload["reason"] = "RETURNED"
    body = {
        "messageId": str(message_id),
        "type": type_,
        "occurredAt": "2026-12-10T11:59:00Z",
        "schemaVersion": 1,
        "payload": payload,
    }
    return message_id, event_id, json.dumps(body).encode()


def test_a_failed_ticket_message_is_stored_like_one_of_g2s(harness: Harness) -> None:
    message_id, _, body = ticket_message(harness)

    outcome = capture(harness, body, ConnectionError("db down"))

    assert outcome is Outcome.RETRYING
    retry = harness.retry(message_id)
    assert retry is not None
    assert (retry.type, retry.attempts) == ("TicketsIssued", 1)
    assert retry.payload == json.loads(body)


def test_a_failed_ticket_message_ends_in_the_dead_letter_queue(harness: Harness) -> None:
    message_id, _, body = ticket_message(harness, "TicketsCancelled")

    outcomes = [capture(harness, body, RuntimeError("never works")) for _ in range(5)]

    assert outcomes[:4] == [Outcome.RETRYING] * 4
    assert outcomes[4] is Outcome.DEAD_LETTERED
    [dead] = harness.dead(message_id)
    assert (dead.type, dead.reason, dead.attempts) == (
        "TicketsCancelled",
        DeadLetterReason.MAX_RETRIES,
        5,
    )


def test_the_router_applies_a_retried_ticket_message(harness: Harness) -> None:
    """End to end: a ticket message that failed once (the database was down) is applied by the
    retry, through G3's handler, and the retry disappears."""
    message_id, event_id, body = ticket_message(harness)
    capture(harness, body, ConnectionError("db down"))
    routed = partial(routing.handle, sessionmaker=harness.sessions)

    # `capture` stamps the failure with the real clock, so look at the table well after it.
    asyncio.run(
        dlq.retry_due(
            harness.sessions,
            routed,
            policy=POLICY,
            now=datetime.now(UTC) + timedelta(minutes=1),
            only=harness.message_ids,
        )
    )

    assert harness.retry(message_id) is None
    assert len(harness.tickets(event_id)) == 1


def test_the_router_replays_a_dead_ticket_message(harness: Harness) -> None:
    message_id, event_id, body = ticket_message(harness)
    for _ in range(5):
        capture(harness, body, RuntimeError("never works"))
    [dead] = harness.dead(message_id)
    routed = partial(routing.handle, sessionmaker=harness.sessions)

    entry, error = harness.run(lambda s: dlq.replay(s, dead.dlq_id, routed))

    assert error is None
    assert entry.resolution is DeadLetterResolution.REPLAYED
    assert len(harness.tickets(event_id)) == 1


def test_the_router_sends_each_message_to_the_handler_of_its_type(harness: Harness) -> None:
    _, event_id, ticket_body = ticket_message(harness)
    event_message_id, event_payload = harness.new_message()
    event_body = json.dumps(event_payload).encode()
    routed = partial(routing.handle, sessionmaker=harness.sessions)

    assert asyncio.run(routed(ticket_body)) is HandlerOutcome.PROCESSED
    assert asyncio.run(routed(event_body)) is HandlerOutcome.PROCESSED

    assert len(harness.tickets(event_id)) == 1
    assert harness.event(UUID(event_payload["payload"]["eventId"])) is not None
    assert routing.identify(ticket_body)[1] == "TicketsIssued"
    assert routing.identify(event_body) == (event_message_id, "EventCompleted")


def test_a_late_retry_of_an_issue_does_not_undo_the_cancellation(harness: Harness) -> None:
    """The order retries can create: the TicketsIssued fails and waits, the TicketsCancelled for
    the same ticket arrives meanwhile and is applied, then the retry of the issue runs."""
    ticket_id = uuid4()
    issued_id, event_id, issued = ticket_message(harness, ticket_id=ticket_id)
    _, _, cancelled = ticket_message(
        harness, "TicketsCancelled", event_id=event_id, ticket_id=ticket_id
    )
    capture(harness, issued, ConnectionError("db down"))
    routed = partial(routing.handle, sessionmaker=harness.sessions)
    assert asyncio.run(routed(cancelled)) is HandlerOutcome.PROCESSED

    harness.retry_due(routed, now=datetime.now(UTC) + timedelta(minutes=1))

    assert harness.retry(issued_id) is None  # the retry ran and is done
    [ticket] = harness.tickets(event_id)
    assert ticket.status is TicketStatus.RETURNED  # still cancelled


def test_a_late_retry_of_a_completion_does_not_reopen_a_cancelled_event(
    harness: Harness,
) -> None:
    completed_id, completed = harness.new_message()
    event_id = UUID(completed["payload"]["eventId"])
    cancelled = {
        "messageId": str(uuid4()),
        "type": "EventCancelled",
        "occurredAt": "2026-12-10T12:30:00Z",
        "schemaVersion": 1,
        "payload": {"eventId": str(event_id), "reason": "Sample", "reservationId": str(uuid4())},
    }
    harness.message_ids.add(UUID(cancelled["messageId"]))
    capture(harness, json.dumps(completed).encode(), ConnectionError("db down"))
    routed = partial(routing.handle, sessionmaker=harness.sessions)
    assert asyncio.run(routed(json.dumps(cancelled).encode())) is HandlerOutcome.PROCESSED

    harness.retry_due(routed, now=datetime.now(UTC) + timedelta(minutes=1))

    assert harness.retry(completed_id) is None
    event = harness.event(event_id)
    assert event is not None
    assert event.status is EventStatus.CANCELLED


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b'["a", "list"]',
        b'{"type": "TicketsIssued"}',  # a ticket message that breaks G3's contract
        b'{"type": "SomethingElse", "messageId": "x"}',
    ],
)
def test_a_message_that_is_not_valid_is_ignored_by_the_router(
    harness: Harness, body: bytes
) -> None:
    routed = partial(routing.handle, sessionmaker=harness.sessions)

    assert asyncio.run(routed(body)) is HandlerOutcome.IGNORED
    with pytest.raises(ValueError, match=r"."):
        routing.identify(body)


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
