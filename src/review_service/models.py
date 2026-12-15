"""Tables owned by the service (report §4.1). IDs of other services are logical refs, no FKs."""

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Enum,
    MetaData,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    false,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Target(StrEnum):
    EVENT = "EVENT"
    VENUE = "VENUE"


class EventStatus(StrEnum):
    ENDED = "ENDED"
    CANCELLED = "CANCELLED"


class InvitationStatus(StrEnum):
    PENDING = "PENDING"
    SENT = "SENT"
    SKIPPED = "SKIPPED"


class TicketStatus(StrEnum):
    VALID = "VALID"
    RETURNED = "RETURNED"  # the holder gave it back (G3's reason RETURNED)
    EVENT_CANCELLED = "EVENT_CANCELLED"  # G3 cancelled it with its Event


class DeadLetterReason(StrEnum):
    MAX_RETRIES = "MAX_RETRIES"


class DeadLetterResolution(StrEnum):
    REPLAYED = "REPLAYED"
    DISCARDED = "DISCARDED"


def varchar(enum: type[StrEnum], length: int) -> Enum:
    """A plain VARCHAR(length) column that reads and writes a Python enum."""
    return Enum(enum, native_enum=False, length=length)


class Base(DeclarativeBase):
    metadata = MetaData(
        naming_convention={
            "pk": "pk_%(table_name)s",
            "uq": "uq_%(table_name)s_%(column_0_N_name)s",
            "ck": "ck_%(table_name)s_%(constraint_name)s",
            "ix": "ix_%(column_0_label)s",
        }
    )
    type_annotation_map = {datetime: DateTime(timezone=True), str: Text, dict[str, Any]: JSONB}


class Review(Base):
    __tablename__ = "reviews"
    __table_args__ = (
        UniqueConstraint("user_id", "event_id", "target"),  # one review per user/event/target
        CheckConstraint("rating BETWEEN 1 AND 5", name="rating"),
    )

    review_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(index=True)
    event_id: Mapped[uuid.UUID] = mapped_column(index=True)
    target: Mapped[Target] = mapped_column(varchar(Target, 5))
    venue_id: Mapped[uuid.UUID | None] = mapped_column(index=True)  # set when target = VENUE
    rating: Mapped[int] = mapped_column(SmallInteger)
    content: Mapped[str | None] = mapped_column(String(2000))
    created_at: Mapped[datetime]
    updated_at: Mapped[datetime | None]


class ReviewableEvent(Base):
    """Projection fed by event.ended / event.cancelled."""

    __tablename__ = "reviewable_events"

    event_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    venue_id: Mapped[uuid.UUID | None]
    # The promoter's userId (the `sub` of their login token), so promoters can't review their
    # own Event. NULL until G2 sends it in EventCompleted.
    promoter_user_id: Mapped[uuid.UUID | None]
    status: Mapped[EventStatus] = mapped_column(varchar(EventStatus, 10))
    changed_at: Mapped[datetime]
    invite_after: Mapped[datetime | None]  # endedAt + INVITATIONS_DELAY_MIN
    invites_done: Mapped[bool] = mapped_column(server_default=false())


class ReviewInvitation(Base):
    """One row per invited attendee."""

    __tablename__ = "review_invitations"

    event_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    status: Mapped[InvitationStatus] = mapped_column(varchar(InvitationStatus, 10))
    attempts: Mapped[int] = mapped_column(SmallInteger, server_default="0")
    sent_at: Mapped[datetime | None]


class TicketHolder(Base):
    """One row per ticket G3 issued (WP5, ticket_holders/): who holds it, and whether it's valid.

    Fed by G3's TicketsIssued and TicketsCancelled. A holder of a VALID ticket when the Event ends
    attended it, as far as anyone can tell: G3 doesn't check tickets at the door.
    """

    __tablename__ = "ticket_holders"

    ticket_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    event_id: Mapped[uuid.UUID] = mapped_column(index=True)
    user_id: Mapped[uuid.UUID]  # G3's holderUserId: the `sub` of G4's login token
    status: Mapped[TicketStatus] = mapped_column(varchar(TicketStatus, 15))
    changed_at: Mapped[datetime]  # occurredAt of the message that set the status


class ProcessedMessage(Base):
    """Consumer idempotency."""

    __tablename__ = "processed_messages"

    message_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    processed_at: Mapped[datetime]


class MessageRetry(Base):
    """Messages whose processing failed, to try again."""

    __tablename__ = "message_retries"

    message_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    # EventCompleted | EventCancelled (G2), TicketsIssued | TicketsCancelled (G3)
    type: Mapped[str] = mapped_column(String(50))
    payload: Mapped[dict[str, Any]]  # the whole message, as received
    attempts: Mapped[int] = mapped_column(SmallInteger, server_default="1")
    last_error: Mapped[str | None]
    first_failed_at: Mapped[datetime]
    last_failed_at: Mapped[datetime]


class DeadLetterMessage(Base):
    """Messages we gave up on, for manual review."""

    __tablename__ = "dead_letter_messages"

    dlq_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    message_id: Mapped[uuid.UUID | None]  # NULL if the message had no readable messageId
    type: Mapped[str | None] = mapped_column(String(50))
    payload: Mapped[str]  # raw body, even if it isn't valid JSON
    reason: Mapped[DeadLetterReason] = mapped_column(varchar(DeadLetterReason, 20))
    last_error: Mapped[str | None]
    attempts: Mapped[int] = mapped_column(SmallInteger)
    dead_at: Mapped[datetime]
    resolved_at: Mapped[datetime | None]  # set when replayed or discarded by hand
    resolution: Mapped[DeadLetterResolution | None] = mapped_column(
        varchar(DeadLetterResolution, 10)
    )  # what was done, set together with resolved_at
    resolved_by: Mapped[uuid.UUID | None]  # the admin who did it
