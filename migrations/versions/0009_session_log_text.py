"""Session Log entries are one free text.

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-28

A row saved before keeps its artifact's title and its steps, as lines of text.
"""

import json
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from app.core.database import UTCDateTime

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("session_logs", sa.Column("text", sa.Text(), nullable=True))
    op.add_column("session_logs", sa.Column("updated_at", UTCDateTime(), nullable=True))
    connection = op.get_bind()
    rows = connection.execute(
        sa.text("SELECT id, artifact_title, steps FROM session_logs")
    ).all()
    for row_id, title, steps in rows:
        text = "\n".join([title, *(step["text"] for step in json.loads(steps))])
        connection.execute(
            sa.text(
                "UPDATE session_logs SET text = :text, updated_at = created_at "
                "WHERE id = :id"
            ),
            {"id": row_id, "text": text},
        )

    # The batch copies the table, and the copy only knows the ids of the rows
    # left. Put back the last id given, so ids of deleted rows stay unused.
    last_id = connection.execute(
        sa.text("SELECT seq FROM sqlite_sequence WHERE name = 'session_logs'")
    ).scalar()
    with op.batch_alter_table(
        "session_logs", table_kwargs={"sqlite_autoincrement": True}
    ) as batch_op:
        batch_op.alter_column("text", existing_type=sa.Text(), nullable=False)
        batch_op.alter_column("updated_at", existing_type=UTCDateTime(), nullable=False)
        batch_op.drop_column("artifact_id")
        batch_op.drop_column("artifact_title")
        batch_op.drop_column("started_at")
        batch_op.drop_column("duration_seconds")
        batch_op.drop_column("steps")
    if last_id is not None:
        connection.execute(
            sa.text("DELETE FROM sqlite_sequence WHERE name = 'session_logs'")
        )
        connection.execute(
            sa.text(
                "INSERT INTO sqlite_sequence (name, seq) "
                "VALUES ('session_logs', :last_id)"
            ),
            {"last_id": last_id},
        )


def downgrade() -> None:
    raise NotImplementedError("The sessions' artifacts and times are gone.")
