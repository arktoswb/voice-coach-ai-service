"""Analytics change feed.

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-09

analytics_changes holds the changes analytics reads: upserts and deletes of
analytics entities, and telemetry events, which are kept nowhere else.
analytics_feed_state is its one row of state.

A DB that already holds rows has no changes for them. The feed's state then
says sequence number 1 is taken and deleted, so a reader starting from 0 is
told to rebuild from the snapshot instead of missing those rows.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from app.core.database import UTCDateTime

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# The tables that held rows before this migration.
EXISTING_TABLES = [
    "users",
    "artifacts",
    "session_logs",
    "feature_requests",
    "contact_messages",
    "agent_calls",
]


def upgrade() -> None:
    op.create_table(
        "analytics_changes",
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("entity", sa.String(), nullable=False),
        sa.Column("entity_id", sa.String(), nullable=False),
        sa.Column("operation", sa.String(), nullable=False),
        sa.Column("payload", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("sequence"),
        sqlite_autoincrement=True,
    )
    with op.batch_alter_table("analytics_changes") as batch_op:
        batch_op.create_index("ix_analytics_changes_created_at", ["created_at"])

    op.create_table(
        "analytics_feed_state",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("deleted_through", sa.Integer(), nullable=False),
        sa.Column("acknowledged_through", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    connection = op.get_bind()
    has_rows = any(
        connection.execute(sa.text(f"SELECT 1 FROM {table} LIMIT 1")).first()
        for table in EXISTING_TABLES
    )
    if has_rows:
        # The next change gets sequence number 2.
        connection.execute(
            sa.text(
                "INSERT INTO sqlite_sequence (name, seq) "
                "VALUES ('analytics_changes', 1)"
            )
        )
    connection.execute(
        sa.text(
            "INSERT INTO analytics_feed_state "
            "(id, deleted_through, acknowledged_through) VALUES (1, :taken, 0)"
        ),
        {"taken": 1 if has_rows else 0},
    )


def downgrade() -> None:
    op.drop_table("analytics_feed_state")
    op.drop_table("analytics_changes")
