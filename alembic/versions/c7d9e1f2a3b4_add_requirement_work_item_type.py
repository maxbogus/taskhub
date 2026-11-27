"""add requirement work item type

The ``workitemtype`` column grows from varchar(7) (the longest old value,
``feature``) to varchar(11) (``requirement``). SQLite has no
``ALTER COLUMN TYPE``, so the change goes through ``batch_alter_table``;
PostgreSQL accepts a plain ``ALTER COLUMN`` rendered from the same call.

Downgrade removes the enum value again. On SQLite the text of an existing
``requirement`` row survives (no CHECK constraint); on PostgreSQL the rollback
fails loudly while such rows exist — that is the honest outcome of rolling
back a feature that is already in use.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c7d9e1f2a3b4"
down_revision: str | None = "b2f4c8e1a903"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD_TYPE = sa.Enum("epic", "feature", "task", "subtask", name="workitemtype", native_enum=False)
NEW_TYPE = sa.Enum(
    "epic",
    "feature",
    "task",
    "subtask",
    "requirement",
    name="workitemtype",
    native_enum=False,
)


def upgrade() -> None:
    with op.batch_alter_table("work_item") as batch_op:
        batch_op.alter_column(
            "type",
            existing_type=OLD_TYPE,
            type_=NEW_TYPE,
            existing_nullable=False,
        )


def downgrade() -> None:
    with op.batch_alter_table("work_item") as batch_op:
        batch_op.alter_column(
            "type",
            existing_type=NEW_TYPE,
            type_=OLD_TYPE,
            existing_nullable=False,
        )
