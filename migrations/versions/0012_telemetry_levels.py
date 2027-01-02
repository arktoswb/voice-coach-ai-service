"""Telemetry events have a level, also those analytics has not read yet.

Revision ID: 0012
Revises: 0011
Create Date: 2027-01-02
"""

import json
from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# The levels as of this migration, of the events that are not info. A task that
# failed is an error.
LEVELS = {
    "user_deleted": "warning",
    "speech_generated": "success",
    "create_finished": "success",
    "remake_finished": "success",
    "step_media_finished": "success",
    # Events of the website.
    "client_error": "error",
    "player_issue": "warning",
    "voice_command_unmatched": "debug",
    "screen_loaded": "debug",
    "clicked": "debug",
    "overlay_opened": "debug",
    "overlay_closed": "debug",
    "editor_opened": "debug",
    "editor_closed": "debug",
}


def _level(event: dict[str, Any]) -> str:
    if (event.get("event_data") or {}).get("task_status") == "failed":
        return "error"
    return LEVELS.get(event["event"], "info")


def upgrade() -> None:
    connection = op.get_bind()
    rows = connection.execute(
        sa.text(
            "SELECT sequence, payload FROM analytics_changes "
            "WHERE operation = 'telemetry_event'"
        )
    ).all()
    for sequence, payload in rows:
        event = json.loads(payload)
        if "level" in event:
            continue
        connection.execute(
            sa.text(
                "UPDATE analytics_changes SET payload = :payload "
                "WHERE sequence = :sequence"
            ),
            {
                "sequence": sequence,
                "payload": json.dumps({**event, "level": _level(event)}),
            },
        )


def downgrade() -> None:
    raise NotImplementedError("Events keep their level.")
