from datetime import datetime

from sqlalchemy import ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base, UTCDateTime, utc_now
from app.models.analytics_change import JSON_TEXT


class SessionLog(Base):
    """One finished coach session in the user's Session Log."""

    __tablename__ = "session_logs"
    # Ids are never reused: telemetry holds them after a row is deleted.
    __table_args__ = {"sqlite_autoincrement": True}

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    # When the row was saved.
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utc_now)
    # The artifact played. No foreign key: the row outlives the artifact, and
    # artifact ids are never reused.
    artifact_id: Mapped[int] = mapped_column(Integer)
    # The artifact's title when the session was logged.
    artifact_title: Mapped[str] = mapped_column(String)
    # When the session started, as the client says.
    started_at: Mapped[datetime] = mapped_column(UTCDateTime)
    duration_seconds: Mapped[int] = mapped_column(Integer)
    # The steps finished, in the order done, as a JSON list of steps copied
    # from the artifact's document then: {"text", "seconds" or "reps",
    # "answer"}. A step done twice, as when the playlist repeats, is listed
    # twice.
    steps: Mapped[str] = mapped_column(Text, info={JSON_TEXT: True})
