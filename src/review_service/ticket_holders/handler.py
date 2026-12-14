"""Who holds which ticket, from G3's messages, and who attended an Event (WP5, #26).

Every message is applied in one transaction, and applying it twice, or in the other order, ends
the same way:

- TicketsIssued adds its tickets as VALID; a ticket we already have keeps its status, so a
  cancellation that arrived first isn't undone.
- TicketsCancelled marks its tickets RETURNED or EVENT_CANCELLED, adding any we haven't seen yet.

So no messageId bookkeeping is needed: G3 republishing a message (its outbox does after a crash)
or the broker redelivering one changes nothing.
"""

import logging
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from review_service.models import TicketHolder, TicketStatus
from review_service.ticket_holders.messages import Message, TicketsCancelled, TicketsIssued, parse

log = logging.getLogger(__name__)


async def handle(body: bytes, sessionmaker: async_sessionmaker[AsyncSession]) -> Message:
    """Apply one raw message. Raises InvalidMessage for a body that can never be applied, and
    whatever the database raises, after rolling back."""
    message = parse(body)
    async with sessionmaker.begin() as session:
        await record(session, message)
    p = message.payload
    log.info(
        "PROCESSED %s messageId=%s eventId=%s: %d ticket(s)",
        message.type,
        message.message_id,
        p.event_id,
        len(p.tickets),
    )
    return message


async def record(session: AsyncSession, message: Message) -> None:
    """Write the message's tickets."""
    p = message.payload
    match message:
        case TicketsIssued():
            status = TicketStatus.VALID
        case TicketsCancelled(payload=cancelled):
            status = TicketStatus(cancelled.reason)
    rows = [
        {
            "ticket_id": ticket_id,
            "event_id": p.event_id,
            "user_id": p.holder_user_id,
            "status": status,
            "changed_at": message.occurred_at,
        }
        # Each ticket once: Postgres refuses an upsert that changes one row twice.
        for ticket_id in dict.fromkeys(ticket.ticket_id for ticket in p.tickets)
    ]
    stmt = insert(TicketHolder).values(rows)
    if status is TicketStatus.VALID:
        stmt = stmt.on_conflict_do_nothing(index_elements=[TicketHolder.ticket_id])
    else:
        stmt = stmt.on_conflict_do_update(
            index_elements=[TicketHolder.ticket_id],
            set_={"status": stmt.excluded.status, "changed_at": stmt.excluded.changed_at},
        )
    await session.execute(stmt)


async def attendees(session: AsyncSession, event_id: UUID) -> list[UUID]:
    """The users who hold a valid ticket for the Event: once it has ended, who attended it.

    Each user once, however many tickets they hold. Tickets sold before our queue existed are
    missing: RabbitMQ drops messages no queue is bound for.
    """
    stmt = (
        select(TicketHolder.user_id)
        .where(TicketHolder.event_id == event_id, TicketHolder.status == TicketStatus.VALID)
        .distinct()
        .order_by(TicketHolder.user_id)
    )
    return list((await session.scalars(stmt)).all())
