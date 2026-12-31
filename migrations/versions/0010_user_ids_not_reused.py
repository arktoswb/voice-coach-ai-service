"""User ids are never reused.

SQLite gives a deleted newest row's id to the next row unless the table uses
AUTOINCREMENT, which it gets only when the table is created: the table is
copied into a new one.

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-31
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table(
        "users", recreate="always", table_kwargs={"sqlite_autoincrement": True}
    ):
        pass


def downgrade() -> None:
    with op.batch_alter_table(
        "users", recreate="always", table_kwargs={"sqlite_autoincrement": False}
    ):
        pass
