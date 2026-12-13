"""add subscription

Revision ID: e5f6a7b8c9d0
Revises: d4a1c7e9b2f0
Create Date: 2026-12-09 21:30:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e5f6a7b8c9d0"
down_revision: str | None = "d4a1c7e9b2f0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "subscription",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("provider", sa.String(length=120), nullable=False),
        sa.Column("usd_per_month_micro", sa.Integer(), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("archived_at", sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("provider", name="uq_subscription_provider"),
    )
    op.create_index("ix_subscription_provider", "subscription", ["provider"])


def downgrade() -> None:
    op.drop_index("ix_subscription_provider", table_name="subscription")
    op.drop_table("subscription")
