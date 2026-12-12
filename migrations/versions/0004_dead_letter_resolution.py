"""dead_letter_messages.resolution and resolved_by: how and by whom a dead letter was resolved

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-10 20:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: str | Sequence[str] | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Nullable: open rows have neither, and rows resolved before this migration keep NULL.
    op.add_column(
        "dead_letter_messages",
        sa.Column(
            "resolution",
            sa.Enum(
                "REPLAYED", "DISCARDED", name="deadletterresolution", native_enum=False, length=10
            ),
            nullable=True,
        ),
    )
    op.add_column("dead_letter_messages", sa.Column("resolved_by", sa.Uuid(), nullable=True))


def downgrade() -> None:
    op.drop_column("dead_letter_messages", "resolved_by")
    op.drop_column("dead_letter_messages", "resolution")
