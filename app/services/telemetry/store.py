"""Where accepted telemetry events go.

For now a JSON Lines file, one record per line, at the path in the telemetry
config. When the service gets its database, events move to a table there.
"""

from pathlib import Path
from typing import Any

from starlette.requests import Request

from app.core.config import AppConfig
from app.services.telemetry.events import TelemetryRecord, record_from_server


class TelemetryStore:
    def __init__(self, path: Path) -> None:
        self.path = path

    def append(self, records: list[TelemetryRecord]) -> None:
        if not records:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as file:
            for record in records:
                file.write(record.model_dump_json() + "\n")

    def read(self) -> list[TelemetryRecord]:
        if not self.path.exists():
            return []
        # Split on the newline append() writes, not splitlines(): JSON keeps
        # characters such as U+2028 unescaped inside strings.
        lines = self.path.read_text(encoding="utf-8").split("\n")
        return [TelemetryRecord.model_validate_json(line) for line in lines if line]


def emit(
    request: Request,
    event: str,
    *,
    user_id: str | None,
    state_before: dict[str, Any] | None = None,
    state_after: dict[str, Any] | None = None,
    data: dict[str, Any] | None = None,
) -> TelemetryRecord:
    """Emit a server event for this request and store it."""
    config: AppConfig = request.app.state.config
    store: TelemetryStore = request.app.state.telemetry_store
    record = record_from_server(
        config.telemetry,
        request,
        event,
        user_id=user_id,
        state_before=state_before,
        state_after=state_after,
        data=data,
    )
    store.append([record])
    return record
