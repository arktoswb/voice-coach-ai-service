from datetime import datetime

from sqlalchemy import ForeignKey, Integer, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base, UTCDateTime, utc_now


class Artifact(Base):
    """A user's coach artifact. Everything about it lives in document, one
    JSON document in the format of integration_docs/COACH_ARTIFACT_SCHEMA.md,
    so nothing outside it can drift apart from it."""

    __tablename__ = "artifacts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utc_now)
    # The document as JSON, always repaired and valid when saved.
    document: Mapped[str] = mapped_column(Text)
    # The remakes that can be undone, oldest first, as a JSON list of
    # {"task_id", "document"}: the document a remake replaced, or null when the
    # remake saved this artifact as new. Undo takes the last. A content edit
    # by hand empties it. Holds at most as many as the artifact tasks config
    # says.
    previous_versions: Mapped[str] = mapped_column(Text, default="[]")
