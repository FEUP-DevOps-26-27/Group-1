"""Which handler a stored message belongs to (WP4 for G2's messages and for G3's).

The retry loop and the admin replay get a message back as a body, long after the consumer that
first failed it. They don't know which queue it came from, so the message's own `type` says which
handler runs it: G2's EventCompleted and EventCancelled go to `consumer.handler`, G3's
TicketsIssued and TicketsCancelled to `ticket_holders.handler`.

Both handlers are idempotent, so running a message again is harmless.
"""

import json
import logging
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from review_service.consumer import handler as events
from review_service.consumer import messages as event_messages
from review_service.ticket_holders import handler as tickets
from review_service.ticket_holders import messages as ticket_messages

log = logging.getLogger(__name__)

TICKET_TYPES = frozenset(ticket_messages.ROUTING_KEYS)


def _type_of(body: bytes) -> object:
    try:
        decoded = json.loads(body)
    except ValueError:
        return None
    return decoded.get("type") if isinstance(decoded, dict) else None


def identify(body: bytes) -> tuple[UUID, str]:
    """The `messageId` and `type` of a valid message from either group.

    Raises a ValueError (InvalidMessage) if the body is neither a valid G2 nor a valid G3 message.
    """
    if _type_of(body) in TICKET_TYPES:
        ticket = ticket_messages.parse(body)
        return ticket.message_id, ticket.type
    event = event_messages.parse(body)
    return event.message_id, event.type


async def handle(body: bytes, sessionmaker: async_sessionmaker[AsyncSession]) -> events.Outcome:
    """Apply one stored message with the handler of its type.

    Answers like G2's handler: IGNORED for a body that is not valid, otherwise PROCESSED or
    DUPLICATE. G3's handler raises for an invalid body and has no duplicate case (applying a ticket
    message twice changes nothing), so it is adapted to the same answers.
    """
    if _type_of(body) not in TICKET_TYPES:
        return await events.handle(body, sessionmaker)
    try:
        await tickets.handle(body, sessionmaker)
    except ticket_messages.InvalidMessage as exc:
        log.warning("IGNORED invalid message: %s", exc)
        return events.Outcome.IGNORED
    return events.Outcome.PROCESSED
