"""Saved remakes, kept so they can be undone.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-08
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from app.core.database import UTCDateTime

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "artifact_remakes",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("artifact_id", sa.Integer(), nullable=False),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("task_id", sa.String(), nullable=False),
        sa.Column("saved_as", sa.String(), nullable=False),
        sa.Column("document_before", sa.Text(), nullable=True),
        sa.Column("document_after", sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(["artifact_id"], ["artifacts.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    with op.batch_alter_table("artifact_remakes") as batch_op:
        batch_op.create_index("ix_artifact_remakes_artifact_id", ["artifact_id"])


def downgrade() -> None:
    op.drop_table("artifact_remakes")
