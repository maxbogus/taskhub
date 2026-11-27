"""add dependency provenance

``dependency.source`` names who created an edge: the ITSF importer
(``itsf-import``) or a human (``manual``). The importer reconciles — deletes
stale and adds missing — only its own edges, so a hand-made link between two
imported nodes survives a re-import.

The column is nullable on purpose: rows created before this migration have an
unknown origin, and guessing it would silently enable deletion of a human's
link. Those rows are left alone.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d4a1c7e9b2f0"
down_revision: str | None = "c7d9e1f2a3b4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("dependency", sa.Column("source", sa.String(length=32), nullable=True))


def downgrade() -> None:
    # SQLite has no DROP COLUMN before 3.35; the batch copy works on both
    # backends and keeps the foreign keys to ``work_item`` intact.
    with op.batch_alter_table("dependency") as batch_op:
        batch_op.drop_column("source")
