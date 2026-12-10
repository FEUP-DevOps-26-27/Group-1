"""reviewable_events.promoter_user_id, so promoters can't review their own Event

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-10 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | Sequence[str] | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Nullable: G2 doesn't send it yet, and older rows don't have it.
    op.add_column("reviewable_events", sa.Column("promoter_user_id", sa.Uuid(), nullable=True))


def downgrade() -> None:
    op.drop_column("reviewable_events", "promoter_user_id")
