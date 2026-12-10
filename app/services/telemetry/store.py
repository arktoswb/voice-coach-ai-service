"""Where accepted telemetry events go: the change feed, and nowhere else.

The service only emits and accepts events; analytics reads them from the feed
and keeps them. Each event is a telemetry_event change under the telemetry
entity of the change feed config, with its event_id as entity id. Analytics
stores an event once by its event_id, so a resent event changes nothing there.
Events leave the feed by its retention rules.
"""

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from starlette.requests import Request

from app.core.config import AppConfig
from app.models import AnalyticsChange
from app.services.analytics_change_feed.recorder import record_telemetry
from app.services.telemetry.events import TelemetryRecord, record_from_server


class TelemetryStore:
    def __init__(
        self, config: AppConfig, session_factory: sessionmaker[Session]
    ) -> None:
        self.config = config
        self.session_factory = session_factory

    def append(self, records: list[TelemetryRecord]) -> None:
        """Put the records in the feed, in one transaction. An event_id
        repeated in the batch goes in once, as first received, as analytics
        keeps it."""
        if not records:
            return
        unique: dict[str, TelemetryRecord] = {}
        for record in records:
            unique.setdefault(str(record.event_id), record)
        with self.session_factory() as db:
            for event_id, record in unique.items():
                record_telemetry(
                    db, self.config, event_id, record.model_dump(mode="json")
                )
            db.commit()

    def read(self) -> list[TelemetryRecord]:
        """The events still in the feed, oldest first."""
        entity = self.config.analytics_change_feed.telemetry.entity
        with self.session_factory() as db:
            query = (
                select(AnalyticsChange.payload)
                .where(AnalyticsChange.entity == entity)
                .order_by(AnalyticsChange.sequence)
            )
            return [
                TelemetryRecord.model_validate_json(payload)
                for payload in db.scalars(query)
                if payload is not None
            ]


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
