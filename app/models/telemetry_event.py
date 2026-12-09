from datetime import datetime
from typing import Any

from sqlalchemy import JSON, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base, UTCDateTime


class TelemetryEvent(Base):
    """One accepted telemetry event, server or client, in the stored record
    format of integration_docs/TELEMETRY.md: one column per field."""

    __tablename__ = "telemetry_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # Unique, so a resent event is dropped as a duplicate.
    event_id: Mapped[str] = mapped_column(String, unique=True)
    event: Mapped[str] = mapped_column(String, index=True)
    emitter: Mapped[str] = mapped_column(String)
    time_server: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
    # ISO 8601 with the user's UTC offset, which a UTC datetime column would
    # drop.
    time_user: Mapped[str | None] = mapped_column(String)
    # A string, as clients send it; no foreign key, since events outlive the
    # user.
    user_id: Mapped[str | None] = mapped_column(String, index=True)
    session_id: Mapped[str | None] = mapped_column(String)
    client_system: Mapped[dict[str, Any] | None] = mapped_column(
        JSON(none_as_null=True)
    )
    client_version: Mapped[str | None] = mapped_column(String)
    api_version: Mapped[str] = mapped_column(String)
    state_before: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True))
    state_after: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True))
    event_data: Mapped[dict[str, Any]] = mapped_column(JSON)
