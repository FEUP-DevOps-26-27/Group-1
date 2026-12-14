"""The messages we consume from G3 (Ticketing). This file is the whole contract.

G3 publishes them on its exchange, `ticketing.events`, with the message type as routing key, in the
envelope agreed between the groups (G3's libs/common/src/messaging/contracts.ts and messages.ts):

    {"messageId": "<uuid>", "type": "TicketsIssued", "occurredAt": "...", "schemaVersion": 1,
     "payload": {"reservationId": "<uuid>", "eventId": "<uuid>", "holderUserId": "<uuid>",
                 "tickets": [{"ticketId": "<uuid>", "ticketTypeId": "<uuid>", "price": "25.00"}]}}

    {"messageId": "<uuid>", "type": "TicketsCancelled", "occurredAt": "...", "schemaVersion": 1,
     "payload": {"eventId": "<uuid>", "holderUserId": "<uuid>", "reason": "RETURNED",
                 "tickets": [{"ticketId": "<uuid>", "reservationId": "<uuid>", "price": "25.00"}]}}

reason is RETURNED (one ticket given back) or EVENT_CANCELLED (every valid ticket of a cancelled
Event, one message per holder). We read only the ids and the reason; prices and anything G3 adds
later are ignored.
"""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
)
from pydantic.alias_generators import to_camel

TICKETS_ISSUED = "TicketsIssued"
TICKETS_CANCELLED = "TicketsCancelled"
# By the cross-group broker rule the routing key is the message type.
ROUTING_KEYS = (TICKETS_ISSUED, TICKETS_CANCELLED)


class InvalidMessage(ValueError):
    """The body can't be handled: not JSON, unknown type or version, or bad fields."""


class _Camel(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, frozen=True)


class Ticket(_Camel):
    ticket_id: UUID


class TicketsIssuedPayload(_Camel):
    event_id: UUID
    holder_user_id: UUID
    tickets: list[Ticket] = Field(min_length=1)


class TicketsCancelledPayload(_Camel):
    event_id: UUID
    holder_user_id: UUID
    reason: Literal["RETURNED", "EVENT_CANCELLED"]
    tickets: list[Ticket] = Field(min_length=1)


class _Header(_Camel):
    message_id: UUID
    schema_version: Literal[1]
    occurred_at: AwareDatetime


class TicketsIssued(_Header):
    type: Literal["TicketsIssued"]
    payload: TicketsIssuedPayload


class TicketsCancelled(_Header):
    type: Literal["TicketsCancelled"]
    payload: TicketsCancelledPayload


Message = TicketsIssued | TicketsCancelled
_adapter: TypeAdapter[Message] = TypeAdapter(Annotated[Message, Field(discriminator="type")])


def parse(body: bytes) -> Message:
    """Validate a raw message body. Raises InvalidMessage with a short, loggable reason."""
    try:
        return _adapter.validate_json(body)
    except ValidationError as exc:
        errors = exc.errors(include_url=False, include_input=False)
        reason = "; ".join(
            f"{'.'.join(str(p) for p in e['loc']) or 'body'}: {e['msg']}" for e in errors[:3]
        )
        raise InvalidMessage(reason) from exc
