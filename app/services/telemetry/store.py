"""Where accepted telemetry events go: the telemetry_events table, one row
per event. Each stored event also writes its change for the change feed, in
the same transaction. A resent event, one whose event_id is already stored, is dropped
as a duplicate.
"""

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from starlette.requests import Request

from app.core.config import AppConfig
from app.models import TelemetryEvent
from app.services.change_feed.recorder import record_upsert
from app.services.telemetry.events import TelemetryRecord, record_from_server


def _row(record: TelemetryRecord) -> TelemetryEvent:
    return TelemetryEvent(
        event_id=str(record.event_id),
        event=record.event,
        emitter=record.emitter,
        time_server=record.time_server,
        time_user=record.time_user.isoformat() if record.time_user else None,
        user_id=record.user_id,
        session_id=record.session_id,
        client_system=record.client_system,
        client_version=record.client_version,
        api_version=record.api_version,
        state_before=record.state_before,
        state_after=record.state_after,
        event_data=record.event_data,
    )


def _record(row: TelemetryEvent) -> TelemetryRecord:
    return TelemetryRecord.model_validate(
        {
            "event_id": row.event_id,
            "event": row.event,
            "emitter": row.emitter,
            "time_server": row.time_server,
            "time_user": row.time_user,
            "user_id": row.user_id,
            "session_id": row.session_id,
            "client_system": row.client_system,
            "client_version": row.client_version,
            "api_version": row.api_version,
            "state_before": row.state_before,
            "state_after": row.state_after,
            "event_data": row.event_data,
        }
    )


class TelemetryStore:
    def __init__(
        self, config: AppConfig, session_factory: sessionmaker[Session]
    ) -> None:
        self.config = config
        self.session_factory = session_factory

    def append(self, records: list[TelemetryRecord]) -> None:
        """Store the records, dropping those already stored, in one
        transaction."""
        if not records:
            return
        with self.session_factory() as db:
            ids = [str(r.event_id) for r in records]
            stored = set(
                db.scalars(
                    select(TelemetryEvent.event_id).where(
                        TelemetryEvent.event_id.in_(ids)
                    )
                )
            )
            for record in records:
                if str(record.event_id) not in stored:
                    stored.add(str(record.event_id))
                    row = _row(record)
                    db.add(row)
                    record_upsert(db, self.config, row)
            db.commit()

    def read(self) -> list[TelemetryRecord]:
        """Every stored event, oldest first."""
        with self.session_factory() as db:
            rows = db.scalars(select(TelemetryEvent).order_by(TelemetryEvent.id))
            return [_record(row) for row in rows]


def emit(
    request: Request,
    event: str,
    *,
    user_id: str | None,
    state_before: dict[str, Any] | None = None,
    state_after: dict[str, Any] | None = None,
    event_data: dict[str, Any] | None = None,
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
        event_data=event_data,
    )
    store.append([record])
    return record
