"""Artifacts no longer have voice commands of their own: drop voice_commands
from every stored document, and from the documents kept to undo changes.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-09
"""

import json
from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _without(document: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in document.items() if k != "voice_commands"}


def upgrade() -> None:
    connection = op.get_bind()
    rows = connection.execute(
        sa.text("SELECT id, document, previous_versions FROM artifacts")
    ).all()
    for artifact_id, document, previous_versions in rows:
        versions = json.loads(previous_versions)
        for entry in versions:
            if entry.get("document") is not None:
                entry["document"] = _without(entry["document"])
        connection.execute(
            sa.text(
                "UPDATE artifacts SET document = :document, "
                "previous_versions = :versions WHERE id = :id"
            ),
            {
                "id": artifact_id,
                "document": json.dumps(_without(json.loads(document))),
                "versions": json.dumps(versions),
            },
        )


def downgrade() -> None:
    connection = op.get_bind()
    rows = connection.execute(sa.text("SELECT id, document FROM artifacts")).all()
    for artifact_id, document in rows:
        connection.execute(
            sa.text("UPDATE artifacts SET document = :document WHERE id = :id"),
            {
                "id": artifact_id,
                "document": json.dumps({**json.loads(document), "voice_commands": []}),
            },
        )
