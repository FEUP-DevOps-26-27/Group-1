"""Who attended an Event (WP5, #26): G3's ticket messages, the ticket_holders table, the consumer.

The handler tests run against the database, like test_consumer_handler.py: fresh random ids, and
their rows are deleted afterwards. The broker is faked.
"""

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from review_service.config import settings, sqlalchemy_url
from review_service.consumer.rabbitmq import declare, process_one
from review_service.models import MessageRetry, TicketHolder, TicketStatus
from review_service.ticket_holders import handler, service
from review_service.ticket_holders.handler import attendees, handle
from review_service.ticket_holders.messages import (
    ROUTING_KEYS,
    InvalidMessage,
    TicketsCancelled,
    TicketsIssued,
    parse,
)

Sessions = async_sessionmaker[AsyncSession]
ISSUED_AT = datetime(2026, 11, 1, 10, 0, tzinfo=UTC)
RETURNED_AT = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)


class G3:
    """Builds G3's messages, exactly as G3 publishes them, and remembers the Events for cleanup."""

    def __init__(self) -> None:
        self.event_ids: set[UUID] = set()

    def _message(self, type_: str, occurred_at: datetime, payload: dict) -> bytes:
        self.event_ids.add(payload["eventId"])
        body = {
            "messageId": str(uuid4()),
            "type": type_,
            "occurredAt": occurred_at.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "schemaVersion": 1,
            "payload": payload,
        }
        return json.dumps(body, default=str).encode()

    def issued(self, event_id: UUID, user_id: UUID, *ticket_ids: UUID) -> bytes:
        tickets = [{"ticketId": t, "ticketTypeId": uuid4(), "price": "25.00"} for t in ticket_ids]
        payload = {
            "reservationId": uuid4(),
            "eventId": event_id,
            "holderUserId": user_id,
            "tickets": tickets,
        }
        return self._message("TicketsIssued", ISSUED_AT, payload)

    def cancelled(
        self, event_id: UUID, user_id: UUID, *ticket_ids: UUID, reason: str = "RETURNED"
    ) -> bytes:
        tickets = [{"ticketId": t, "reservationId": uuid4(), "price": "25.00"} for t in ticket_ids]
        payload = {
            "eventId": event_id,
            "holderUserId": user_id,
            "reason": reason,
            "tickets": tickets,
        }
        return self._message("TicketsCancelled", RETURNED_AT, payload)


@pytest.fixture
async def sessions() -> AsyncIterator[Sessions]:
    # Our own engine without a pool: pooled connections can't outlive each test's event loop.
    engine = create_async_engine(sqlalchemy_url(settings.database_url), poolclass=NullPool)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
async def g3(sessions: Sessions) -> AsyncIterator[G3]:
    g3 = G3()
    yield g3
    async with sessions.begin() as session:
        await session.execute(delete(TicketHolder).where(TicketHolder.event_id.in_(g3.event_ids)))


async def attendees_of(sessions: Sessions, event_id: UUID) -> list[UUID]:
    async with sessions() as session:
        return await attendees(session, event_id)


async def ticket(sessions: Sessions, ticket_id: UUID) -> TicketHolder | None:
    async with sessions() as session:
        return await session.get(TicketHolder, ticket_id)


# ---------------------------------------------------------------- The contract


def test_parses_g3s_messages_and_ignores_what_we_dont_use() -> None:
    event, user, t1, t2 = uuid4(), uuid4(), uuid4(), uuid4()
    g3 = G3()

    issued = parse(g3.issued(event, user, t1, t2))
    cancelled = parse(g3.cancelled(event, user, t1, reason="EVENT_CANCELLED"))

    assert isinstance(issued, TicketsIssued)
    assert issued.payload.event_id == event
    assert issued.payload.holder_user_id == user
    assert [t.ticket_id for t in issued.payload.tickets] == [t1, t2]
    assert issued.occurred_at == ISSUED_AT
    assert isinstance(cancelled, TicketsCancelled)
    assert cancelled.payload.reason == "EVENT_CANCELLED"


def test_routing_keys_are_the_two_message_types() -> None:
    assert ROUTING_KEYS == ("TicketsIssued", "TicketsCancelled")


def body(**changes: object) -> bytes:
    message = json.loads(G3().issued(uuid4(), uuid4(), uuid4()))
    for path, value in changes.items():
        *parents, key = path.split("__")
        target = message
        for parent in parents:
            target = target[parent]
        target[key] = value
    return json.dumps(message).encode()


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param(b"not json", id="not-json"),
        pytest.param(body(type="ReservationCreated"), id="other-type"),
        pytest.param(body(schemaVersion=2), id="other-version"),
        pytest.param(body(occurredAt="2026-11-01T10:00:00"), id="no-timezone"),
        pytest.param(body(payload__holderUserId="not-a-uuid"), id="bad-user"),
        pytest.param(body(payload__tickets=[]), id="no-tickets"),
        pytest.param(
            json.dumps(
                {**json.loads(G3().cancelled(uuid4(), uuid4(), uuid4())), "payload": None}
            ).encode(),
            id="no-payload",
        ),
    ],
)
def test_invalid_messages_are_refused(raw: bytes) -> None:
    with pytest.raises(InvalidMessage):
        parse(raw)


def test_an_unknown_reason_is_refused() -> None:
    raw = G3().cancelled(uuid4(), uuid4(), uuid4(), reason="EXPIRED")

    with pytest.raises(InvalidMessage, match="reason"):
        parse(raw)


# ---------------------------------------------------------------- ticket_holders


async def test_a_ticket_holder_attends(sessions: Sessions, g3: G3) -> None:
    event, user, t1 = uuid4(), uuid4(), uuid4()

    message = await handle(g3.issued(event, user, t1), sessions)

    assert message.type == "TicketsIssued"
    assert await attendees_of(sessions, event) == [user]
    row = await ticket(sessions, t1)
    assert row is not None
    assert (row.event_id, row.user_id, row.status) == (event, user, TicketStatus.VALID)
    assert row.changed_at == ISSUED_AT


async def test_each_attendee_once_and_only_of_their_event(sessions: Sessions, g3: G3) -> None:
    event, other_event = uuid4(), uuid4()
    ana, rui, eva = sorted([uuid4(), uuid4(), uuid4()])
    await handle(g3.issued(event, ana, uuid4(), uuid4()), sessions)  # two tickets
    await handle(g3.issued(event, rui, uuid4()), sessions)
    await handle(g3.issued(event, ana, uuid4()), sessions)  # a second reservation
    await handle(g3.issued(other_event, eva, uuid4()), sessions)

    assert await attendees_of(sessions, event) == [ana, rui]
    assert await attendees_of(sessions, other_event) == [eva]
    assert await attendees_of(sessions, uuid4()) == []


async def test_returning_one_of_two_tickets_still_attends(sessions: Sessions, g3: G3) -> None:
    event, user, t1, t2 = uuid4(), uuid4(), uuid4(), uuid4()
    await handle(g3.issued(event, user, t1, t2), sessions)

    await handle(g3.cancelled(event, user, t1), sessions)

    assert await attendees_of(sessions, event) == [user]
    returned = await ticket(sessions, t1)
    assert returned is not None
    assert (returned.status, returned.changed_at) == (TicketStatus.RETURNED, RETURNED_AT)


async def test_returning_every_ticket_doesnt_attend(sessions: Sessions, g3: G3) -> None:
    event, user, t1, t2 = uuid4(), uuid4(), uuid4(), uuid4()
    await handle(g3.issued(event, user, t1, t2), sessions)

    await handle(g3.cancelled(event, user, t1), sessions)
    await handle(g3.cancelled(event, user, t2), sessions)

    assert await attendees_of(sessions, event) == []


async def test_a_cancelled_event_has_no_attendees(sessions: Sessions, g3: G3) -> None:
    event, ana, rui, t1, t2 = uuid4(), uuid4(), uuid4(), uuid4(), uuid4()
    await handle(g3.issued(event, ana, t1), sessions)
    await handle(g3.issued(event, rui, t2), sessions)

    await handle(g3.cancelled(event, ana, t1, reason="EVENT_CANCELLED"), sessions)
    await handle(g3.cancelled(event, rui, t2, reason="EVENT_CANCELLED"), sessions)

    assert await attendees_of(sessions, event) == []
    row = await ticket(sessions, t1)
    assert row is not None
    assert row.status == TicketStatus.EVENT_CANCELLED


async def test_a_cancellation_before_its_issue_isnt_undone(sessions: Sessions, g3: G3) -> None:
    event, user, t1 = uuid4(), uuid4(), uuid4()

    await handle(g3.cancelled(event, user, t1), sessions)
    await handle(g3.issued(event, user, t1), sessions)

    assert await attendees_of(sessions, event) == []
    row = await ticket(sessions, t1)
    assert row is not None
    assert row.status == TicketStatus.RETURNED


async def test_the_same_message_twice_changes_nothing(sessions: Sessions, g3: G3) -> None:
    event, user, t1 = uuid4(), uuid4(), uuid4()
    issued, returned = g3.issued(event, user, t1), g3.cancelled(event, user, t1)

    for raw in (issued, returned, issued, returned):  # redeliveries, and G3 republishing
        await handle(raw, sessions)

    assert await attendees_of(sessions, event) == []
    row = await ticket(sessions, t1)
    assert row is not None
    assert row.status == TicketStatus.RETURNED


async def test_a_ticket_listed_twice_in_one_message(sessions: Sessions, g3: G3) -> None:
    event, user, t1 = uuid4(), uuid4(), uuid4()

    await handle(g3.issued(event, user, t1, t1), sessions)
    await handle(g3.cancelled(event, user, t1, t1), sessions)

    row = await ticket(sessions, t1)
    assert row is not None
    assert row.status == TicketStatus.RETURNED


async def test_an_invalid_message_writes_nothing(sessions: Sessions, g3: G3) -> None:
    event = uuid4()
    g3.event_ids.add(event)
    raw = body(payload__eventId=str(event), payload__holderUserId="nobody")

    with pytest.raises(InvalidMessage):
        await handle(raw, sessions)
    assert await attendees_of(sessions, event) == []


# ---------------------------------------------------------------- The consumer


class FakeDelivery:
    def __init__(self, body: bytes) -> None:
        self.body = body
        self.calls: list[str] = []

    async def ack(self) -> None:
        self.calls.append("ack")

    async def nack(self, *, requeue: bool = True) -> None:
        self.calls.append(f"nack(requeue={requeue})")

    async def reject(self, *, requeue: bool = False) -> None:
        self.calls.append(f"reject(requeue={requeue})")


async def test_an_invalid_message_is_dead_lettered(caplog: pytest.LogCaptureFixture) -> None:
    delivery = FakeDelivery(b"not json")

    with caplog.at_level(logging.WARNING):
        await process_one(delivery, service.consume, redelivery_delay=0)

    assert delivery.calls == ["reject(requeue=False)"]
    assert "invalid ticket message" in caplog.text


async def test_a_valid_message_is_handled_then_acked(monkeypatch: pytest.MonkeyPatch) -> None:
    handled: list[bytes] = []

    async def fake_handle(raw: bytes, _sessions: object) -> None:
        handled.append(raw)

    monkeypatch.setattr(handler, "handle", fake_handle)
    delivery = FakeDelivery(b"{}")

    await process_one(delivery, service.consume, redelivery_delay=0)

    assert handled == [b"{}"]
    assert delivery.calls == ["ack"]


async def test_a_failure_hands_the_message_back(monkeypatch: pytest.MonkeyPatch) -> None:
    async def failing_handle(_raw: bytes, _sessions: object) -> None:
        raise ConnectionError("database down")

    monkeypatch.setattr(handler, "handle", failing_handle)
    delivery = FakeDelivery(b"{}")

    await process_one(delivery, service.consume, redelivery_delay=0)

    assert delivery.calls == ["nack(requeue=True)"]


class FakeExchange:
    def __init__(self, name: str) -> None:
        self.name = name


class FakeQueue:
    def __init__(self, name: str, arguments: dict | None) -> None:
        self.name = name
        self.arguments = arguments
        self.bindings: list[tuple[str, str]] = []

    async def bind(self, exchange: FakeExchange, *, routing_key: str) -> None:
        self.bindings.append((exchange.name, routing_key))


class FakeChannel:
    def __init__(self) -> None:
        self.queues: dict[str, FakeQueue] = {}

    async def get_exchange(self, name: str, *, ensure: bool) -> FakeExchange:
        assert ensure, "exchanges must be checked passively"
        return FakeExchange(name)

    async def declare_queue(
        self, name: str, *, durable: bool, arguments: dict | None = None
    ) -> FakeQueue:
        assert durable
        self.queues[name] = FakeQueue(name, arguments)
        return self.queues[name]


async def test_our_queue_is_bound_to_g3s_exchange_for_both_types() -> None:
    channel = FakeChannel()

    queue = await declare(channel, "ticketing.events", "g1.tickets", ROUTING_KEYS)  # type: ignore[arg-type]

    assert queue.bindings == [
        ("ticketing.events", "TicketsIssued"),
        ("ticketing.events", "TicketsCancelled"),
    ]
    assert queue.arguments == {
        "x-dead-letter-exchange": "g1.dlx",
        "x-dead-letter-routing-key": "g1.tickets",
    }
    assert channel.queues["g1.tickets.dlq"].bindings == [("g1.dlx", "g1.tickets")]


async def test_a_stopped_consumer_starts_again(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0
    second_start = asyncio.Event()

    async def run(_: str) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ConnectionError("broker unreachable")
        if calls == 2:
            return  # the connection closed
        second_start.set()
        await asyncio.Event().wait()  # consume until cancelled

    monkeypatch.setattr(service, "run", run)
    task = asyncio.create_task(service.run_forever("amqp://broker", restart_delay=0))
    await asyncio.wait_for(second_start.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert calls == 3


async def test_starts_with_the_broker_consumer(monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[str] = []

    async def run_forever(url: str) -> None:
        started.append(url)

    monkeypatch.setattr(settings, "consumer_enabled", True)
    monkeypatch.setattr(settings, "broker_url", "amqp://broker")
    monkeypatch.setattr(service, "run_forever", run_forever)
    tasks = service.start()
    await asyncio.wait_for(asyncio.gather(*tasks), timeout=1)
    assert started == ["amqp://broker"]
    assert [task.get_name() for task in tasks] == ["tickets-consumer"]


@pytest.mark.parametrize(("enabled", "url"), [(False, "amqp://broker"), (True, None)])
def test_doesnt_start_when_consuming_is_off(
    monkeypatch: pytest.MonkeyPatch, enabled: bool, url: str | None
) -> None:
    monkeypatch.setattr(settings, "consumer_enabled", enabled)
    monkeypatch.setattr(settings, "broker_url", url)
    assert service.start() == []


async def test_a_failed_valid_message_goes_to_the_retries_and_is_acked(
    monkeypatch: pytest.MonkeyPatch, sessions: Sessions, g3: G3
) -> None:
    """WP4 covers G3's messages too: the failure is stored, so the broker doesn't redeliver it."""

    async def failing_handle(_raw: bytes, _sessions: object) -> None:
        raise ConnectionError("database down")

    monkeypatch.setattr(handler, "handle", failing_handle)
    body = g3.issued(uuid4(), uuid4(), uuid4())
    message_id = UUID(json.loads(body)["messageId"])
    delivery = FakeDelivery(body)
    try:
        await service.process(delivery)  # type: ignore[arg-type]

        assert delivery.calls == ["ack"]
        async with sessions() as session:
            retry = await session.get(MessageRetry, message_id)
        assert retry is not None
        assert (retry.type, retry.attempts) == ("TicketsIssued", 1)
        assert retry.last_error == "ConnectionError: database down"
    finally:
        async with sessions.begin() as session:
            await session.execute(delete(MessageRetry).where(MessageRetry.message_id == message_id))


async def test_a_message_that_fails_to_be_stored_goes_back_to_the_broker(
    monkeypatch: pytest.MonkeyPatch, g3: G3
) -> None:
    """If even the failure can't be stored (the database is down), the broker keeps it."""

    async def failing_handle(_raw: bytes, _sessions: object) -> None:
        raise ConnectionError("database down")

    async def failing_capture(*_: object, **__: object) -> None:
        raise ConnectionError("database still down")

    monkeypatch.setattr(handler, "handle", failing_handle)
    monkeypatch.setattr(service.dlq, "capture_failure", failing_capture)
    delivery = FakeDelivery(g3.issued(uuid4(), uuid4(), uuid4()))

    await service.process(delivery)  # type: ignore[arg-type]

    assert delivery.calls == ["nack(requeue=True)"]
