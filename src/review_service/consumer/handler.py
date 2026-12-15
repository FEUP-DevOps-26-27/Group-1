"""Handling one message, independent of the broker (report §5.1.1 and Flow A).

Everything a message changes, including marking it processed, happens in one transaction. The
caller acks only after `handle` returns, so a crash before the commit means the broker redelivers,
and a lost ack after the commit means the redelivery is skipped as a DUPLICATE.
"""

import logging
from datetime import timedelta
from enum import StrEnum

from sqlalchemy import func
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from review_service.config import settings
from review_service.consumer.messages import (
    EventCancelled,
    EventCompleted,
    InvalidMessage,
    Message,
    parse,
)
from review_service.models import EventStatus, ProcessedMessage, ReviewableEvent

log = logging.getLogger(__name__)

# attendees are invited INVITATIONS_DELAY_MIN after the Event ends: 2 h by default (report §5.1)
INVITE_DELAY = timedelta(minutes=settings.invitations_delay_min)


class Outcome(StrEnum):
    PROCESSED = "PROCESSED"
    DUPLICATE = "DUPLICATE"  # messageId seen before: nothing changed
    IGNORED = "IGNORED"  # invalid or unknown message: logged, then dead-lettered by the broker


async def handle(body: bytes, sessionmaker: async_sessionmaker[AsyncSession]) -> Outcome:
    """Apply one raw message. Raises if the database fails, after rolling everything back."""
    try:
        message = parse(body)
    except InvalidMessage as exc:
        log.warning("IGNORED invalid message: %s", exc)
        return Outcome.IGNORED

    async with sessionmaker.begin() as session:
        if not await claim(session, message):
            log.info("DUPLICATE %s messageId=%s skipped", message.type, message.message_id)
            return Outcome.DUPLICATE
        status = await upsert_event(session, message)

    event_id = message.payload.event_id
    if status is None:
        log.info(
            "PROCESSED %s messageId=%s eventId=%s: Event stays CANCELLED",
            message.type,
            message.message_id,
            event_id,
        )
    else:
        log.info(
            "PROCESSED %s messageId=%s eventId=%s → %s",
            message.type,
            message.message_id,
            event_id,
            status,
        )
    return Outcome.PROCESSED


async def claim(session: AsyncSession, message: Message) -> bool:
    """Record the messageId as processed; False if it already was.

    Inserting first (instead of looking it up, then inserting) means two workers can't both
    process the same message: the second one waits on the first one's row, then gets nothing.
    """
    stmt = (
        insert(ProcessedMessage)
        .values(message_id=message.message_id, processed_at=func.now())
        .on_conflict_do_nothing()
        .returning(ProcessedMessage.message_id)
    )
    return (await session.execute(stmt)).scalar_one_or_none() is not None


async def upsert_event(session: AsyncSession, message: Message) -> EventStatus | None:
    """Update the projection. Returns the Event's new status, or None if nothing changed."""
    match message:
        case EventCompleted(payload=p):
            stmt = insert(ReviewableEvent).values(
                event_id=p.event_id,
                venue_id=p.place_id,
                promoter_user_id=p.promoter_user_id,
                status=EventStatus.ENDED,
                changed_at=p.completed_at,
                invite_after=p.completed_at + INVITE_DELAY,
            )
            stmt = stmt.on_conflict_do_update(
                index_elements=[ReviewableEvent.event_id],
                set_={
                    "venue_id": stmt.excluded.venue_id,
                    "promoter_user_id": stmt.excluded.promoter_user_id,
                    "status": stmt.excluded.status,
                    "changed_at": stmt.excluded.changed_at,
                    "invite_after": stmt.excluded.invite_after,
                },
                # CANCELLED is final: a completion sent by mistake doesn't reopen reviews.
                where=ReviewableEvent.status != EventStatus.CANCELLED,
            )
        case EventCancelled(payload=p):
            stmt = insert(ReviewableEvent).values(
                event_id=p.event_id,
                status=EventStatus.CANCELLED,
                changed_at=message.occurred_at,
                invite_after=None,
            )
            stmt = stmt.on_conflict_do_update(
                index_elements=[ReviewableEvent.event_id],
                set_={
                    "status": stmt.excluded.status,
                    "changed_at": stmt.excluded.changed_at,
                    "invite_after": None,  # no invitations for a cancelled Event
                },
            )
    result = await session.execute(stmt.returning(ReviewableEvent.status))
    return result.scalar_one_or_none()
