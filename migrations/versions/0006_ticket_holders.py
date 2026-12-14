"""ticket_holders: who holds each ticket G3 issued, to know who attended an Event (WP5, #26)

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-14 20:00:00.000000

Fed by G3's TicketsIssued and TicketsCancelled (ticket_holders/). reviews_app gets read and write
on it from migration 0005's default privileges.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | Sequence[str] | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "ticket_holders",
        sa.Column("ticket_id", sa.Uuid(), nullable=False),
        sa.Column("event_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column(
            "status",
            sa.Enum(
                "VALID",
                "RETURNED",
                "EVENT_CANCELLED",
                name="ticketstatus",
                native_enum=False,
                length=15,
            ),
            nullable=False,
        ),
        sa.Column("changed_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("ticket_id", name=op.f("pk_ticket_holders")),
    )
    op.create_index(
        op.f("ix_ticket_holders_event_id"), "ticket_holders", ["event_id"], unique=False
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_ticket_holders_event_id"), table_name="ticket_holders")
    op.drop_table("ticket_holders")
