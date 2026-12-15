"""Component tests of the message handler against the database (Neon dev, like test_app.py).

Each test uses fresh random ids and deletes its rows afterwards.
"""

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from review_service.config import settings, sqlalchemy_url
from review_service.consumer import handler
from review_service.consumer.handler import Outcome, handle
from review_service.models import EventStatus, ProcessedMessage, ReviewableEvent

COMPLETED_AT = datetime(2026, 11, 2, 22, 5, tzinfo=UTC)
CANCELLED_AT = datetime(2026, 11, 3, 9, 0, tzinfo=UTC)

Sessions = async_sessionmaker[AsyncSession]


class G2:
    """Builds G2 messages and remembers their ids, so the test can clean up after itself."""

    def __init__(self) -> None:
        self.event_ids: set[UUID] = set()
        self.message_ids: set[UUID] = set()

    def _message(self, type_: str, occurred_at: datetime, payload: dict, msg: UUID | None) -> bytes:
        message_id = msg or uuid4()
        self.message_ids.add(message_id)
        self.event_ids.add(payload["eventId"])
        body = {
            "messageId": str(message_id),
            "type": type_,
            "schemaVersion": 1,
            "occurredAt": occurred_at.isoformat(),
            "payload": payload,
        }
        return json.dumps(body, default=str).encode()

    def completed(
        self,
        event_id: UUID,
        place_id: UUID | None = None,
        msg: UUID | None = None,
        promoter_user_id: UUID | None = None,
    ) -> bytes:
        payload = {
            "eventId": event_id,
            "placeId": place_id or uuid4(),
            "completedAt": COMPLETED_AT.isoformat(),
        }
        if promoter_user_id:
            payload["promoterUserId"] = promoter_user_id
        return self._message("EventCompleted", COMPLETED_AT, payload, msg)

    def cancelled(self, event_id: UUID, msg: UUID | None = None) -> bytes:
        payload = {"eventId": event_id, "reason": "Rain", "reservationId": uuid4()}
        return self._message("EventCancelled", CANCELLED_AT, payload, msg)


@pytest.fixture
async def sessions() -> AsyncIterator[Sessions]:
    # Our own engine without a pool: pooled connections can't outlive each test's event loop.
    engine = create_async_engine(sqlalchemy_url(settings.database_url), poolclass=NullPool)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
async def g2(sessions: Sessions) -> AsyncIterator[G2]:
    g2 = G2()
    yield g2
    async with sessions.begin() as session:
        await session.execute(
            delete(ReviewableEvent).where(ReviewableEvent.event_id.in_(g2.event_ids))
        )
        await session.execute(
            delete(ProcessedMessage).where(ProcessedMessage.message_id.in_(g2.message_ids))
        )


async def event_row(sessions: Sessions, event_id: UUID) -> ReviewableEvent | None:
    async with sessions() as session:
        return await session.get(ReviewableEvent, event_id)


async def was_processed(sessions: Sessions, message_id: UUID) -> bool:
    async with sessions() as session:
        stmt = select(ProcessedMessage).where(ProcessedMessage.message_id == message_id)
        return (await session.execute(stmt)).first() is not None


async def test_completed_opens_the_event_for_reviews(sessions: Sessions, g2: G2) -> None:
    event_id, place_id, msg = uuid4(), uuid4(), uuid4()

    assert await handle(g2.completed(event_id, place_id, msg), sessions) == Outcome.PROCESSED

    row = await event_row(sessions, event_id)
    assert row is not None
    assert row.status == EventStatus.ENDED
    assert row.venue_id == place_id
    assert row.changed_at == COMPLETED_AT
    assert row.invite_after == COMPLETED_AT + timedelta(minutes=5)
    assert row.invites_done is False
    assert row.promoter_user_id is None  # G2 doesn't send it yet
    assert await was_processed(sessions, msg)


async def test_completed_records_the_promoter(sessions: Sessions, g2: G2) -> None:
    event_id, promoter = uuid4(), uuid4()

    await handle(g2.completed(event_id, promoter_user_id=promoter), sessions)

    assert (await event_row(sessions, event_id)).promoter_user_id == promoter


async def test_same_message_id_is_applied_once(sessions: Sessions, g2: G2) -> None:
    event_id, first_place, msg = uuid4(), uuid4(), uuid4()
    await handle(g2.completed(event_id, first_place, msg), sessions)

    # Same messageId, different content: proves the second copy changes nothing.
    outcome = await handle(g2.completed(event_id, uuid4(), msg), sessions)

    assert outcome == Outcome.DUPLICATE
    assert (await event_row(sessions, event_id)).venue_id == first_place


async def test_cancelled_closes_an_ended_event(sessions: Sessions, g2: G2) -> None:
    event_id, place_id = uuid4(), uuid4()
    await handle(g2.completed(event_id, place_id), sessions)

    assert await handle(g2.cancelled(event_id), sessions) == Outcome.PROCESSED

    row = await event_row(sessions, event_id)
    assert row.status == EventStatus.CANCELLED
    assert row.changed_at == CANCELLED_AT
    assert row.invite_after is None
    assert row.venue_id == place_id


async def test_cancelled_is_final(sessions: Sessions, g2: G2) -> None:
    event_id, msg = uuid4(), uuid4()
    await handle(g2.cancelled(event_id), sessions)

    assert await handle(g2.completed(event_id, uuid4(), msg), sessions) == Outcome.PROCESSED

    row = await event_row(sessions, event_id)
    assert row.status == EventStatus.CANCELLED
    assert row.invite_after is None
    assert await was_processed(sessions, msg)  # consumed, so it isn't redelivered forever


async def test_invalid_message_is_ignored(sessions: Sessions, g2: G2) -> None:
    msg = uuid4()
    body = json.loads(g2.completed(uuid4(), msg=msg))
    body["schemaVersion"] = 2

    assert await handle(json.dumps(body).encode(), sessions) == Outcome.IGNORED
    assert not await was_processed(sessions, msg)


async def test_failure_commits_nothing_so_redelivery_works(
    sessions: Sessions, g2: G2, monkeypatch: pytest.MonkeyPatch
) -> None:
    event_id, msg = uuid4(), uuid4()
    body = g2.completed(event_id, uuid4(), msg)

    async def broken_upsert(*_: object) -> None:
        raise RuntimeError("connection lost mid-transaction")

    with monkeypatch.context() as patch:
        patch.setattr(handler, "upsert_event", broken_upsert)
        with pytest.raises(RuntimeError):
            await handle(body, sessions)

    # The messageId was claimed in the same transaction, so it was rolled back too.
    assert not await was_processed(sessions, msg)
    assert await event_row(sessions, event_id) is None

    # The broker redelivers it (we never acked) and this time it goes through.
    assert await handle(body, sessions) == Outcome.PROCESSED
    assert (await event_row(sessions, event_id)).status == EventStatus.ENDED
