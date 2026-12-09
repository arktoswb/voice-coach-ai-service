"""Telemetry: data is renamed event_data.

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-09

Renames the column of stored events, and the key in the payloads of their
changes still waiting in the change feed, so analytics reads only the new
name. The analytics repo renames it in its own copy.
"""

import json
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _rename_payload_key(old: str, new: str) -> None:
    connection = op.get_bind()
    rows = connection.execute(
        sa.text(
            "SELECT sequence, payload FROM changes "
            "WHERE entity = 'telemetry_events' AND payload IS NOT NULL"
        )
    ).all()
    for sequence, text in rows:
        payload = json.loads(text)
        if old not in payload:
            continue
        renamed = {new if key == old else key: value for key, value in payload.items()}
        connection.execute(
            sa.text("UPDATE changes SET payload = :payload WHERE sequence = :sequence"),
            {"payload": json.dumps(renamed), "sequence": sequence},
        )


def upgrade() -> None:
    with op.batch_alter_table("telemetry_events") as batch_op:
        batch_op.alter_column("data", new_column_name="event_data")
    _rename_payload_key("data", "event_data")


def downgrade() -> None:
    _rename_payload_key("event_data", "data")
    with op.batch_alter_table("telemetry_events") as batch_op:
        batch_op.alter_column("event_data", new_column_name="data")
