from datetime import datetime

from sqlalchemy import ForeignKey, Integer, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base, UTCDateTime, utc_now
from app.models.analytics_change import JSON_TEXT


class Artifact(Base):
    """A user's coach artifact. Everything about it lives in document, one
    JSON document in the format of integration_docs/COACH_ARTIFACT_SCHEMA.md,
    so nothing outside it can drift apart from it."""

    __tablename__ = "artifacts"
    # Ids are never reused, as with a Postgres sequence. Without it, SQLite
    # gives a deleted newest artifact's id to the next one, and telemetry,
    # analytics and running tasks that hold the old id would mix the two.
    __table_args__ = {"sqlite_autoincrement": True}

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utc_now)
    # The document as JSON, always repaired and valid when saved.
    document: Mapped[str] = mapped_column(Text, info={JSON_TEXT: True})
    # The content changes that can be undone, oldest first, as a JSON list of
    # {"origin", "task_id", "document"}: who made the change (manual or ai),
    # the remake task for ai, and the document it replaced, or null when a
    # remake saved this artifact as new. Undo takes the last. Holds at most as
    # many as the artifacts config says.
    previous_versions: Mapped[str] = mapped_column(
        Text, default="[]", info={JSON_TEXT: True}
    )
