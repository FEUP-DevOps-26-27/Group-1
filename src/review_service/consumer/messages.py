"""The messages we consume from G2 (Events). This file is the whole contract.

Format confirmed by G2 on 2026-12-10 (fields at the top, event data inside "payload"; timestamps
ISO-8601 UTC like 2026-12-20T23:05:00.000Z):

    {"messageId": "<uuid>", "type": "EventCompleted", "occurredAt": "...", "schemaVersion": 1,
     "payload": {"eventId": "<uuid>", "placeId": "<uuid>", "completedAt": "...",
                 "promoterUserId": "<uuid>"}}

    {"messageId": "<uuid>", "type": "EventCancelled", "occurredAt": "...", "schemaVersion": 1,
     "payload": {"eventId": "<uuid>", "reason": "...", "reservationId": "<uuid>"}}

placeId is G5's venueId. promoterUserId is still to be agreed with G2 (see EventCompletedPayload).
AMQP properties and headers are not part of the contract; G2's W3C `traceparent` header only
continues the trace (rabbitmq.py, observability/tracing.py).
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

EVENT_COMPLETED = "EventCompleted"
EVENT_CANCELLED = "EventCancelled"
# By the cross-group broker rule the routing key is the message type.
ROUTING_KEYS = (EVENT_COMPLETED, EVENT_CANCELLED)


class InvalidMessage(ValueError):
    """The body can't be handled: not JSON, unknown type or version, or bad fields."""


class _Camel(BaseModel):
    # Extra fields (reason, reservationId, anything G2 adds later) are ignored.
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, frozen=True)


class EventCompletedPayload(_Camel):
    event_id: UUID
    place_id: UUID  # G5's venueId
    completed_at: AwareDatetime  # when G2 marked it COMPLETED, always after its endDateTime
    # The promoter's userId (the `sub` of their login token), so WP1 can stop promoters reviewing
    # their own Event. Not G2's promoterId, which is a different id. Optional until G2 sends it.
    promoter_user_id: UUID | None = None


class EventCancelledPayload(_Camel):
    event_id: UUID


class _Header(_Camel):
    message_id: UUID
    schema_version: Literal[1]
    occurred_at: AwareDatetime


class EventCompleted(_Header):
    type: Literal["EventCompleted"]
    payload: EventCompletedPayload


class EventCancelled(_Header):
    type: Literal["EventCancelled"]
    payload: EventCancelledPayload


Message = EventCompleted | EventCancelled
_adapter: TypeAdapter[Message] = TypeAdapter(Annotated[Message, Field(discriminator="type")])


def parse(body: bytes) -> Message:
    """Validate a raw message body. Raises InvalidMessage with a short, loggable reason."""
    try:
        return _adapter.validate_json(body)
    except ValidationError as exc:
        raise InvalidMessage(_reason(exc)) from exc


def _reason(exc: ValidationError) -> str:
    errors = exc.errors(include_url=False, include_input=False)
    return "; ".join(
        f"{'.'.join(str(p) for p in e['loc']) or 'body'}: {e['msg']}" for e in errors[:3]
    )
