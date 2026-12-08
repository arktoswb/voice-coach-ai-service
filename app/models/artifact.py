from datetime import datetime
from enum import StrEnum

from sqlalchemy import ForeignKey, Integer, String, Text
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


class RemakeSavedAs(StrEnum):
    """How a remake was saved."""

    # The artifact's content was replaced.
    REPLACED = "replaced"
    # The request no longer fit the artifact, so a new one was saved and the
    # remade one kept unchanged.
    NEW = "new"


class ArtifactRemake(Base):
    """A saved remake, kept so it can be undone. Undo puts document_before
    back, or deletes a new artifact, and deletes this row, so the newest row
    of an artifact is the next to undo. Only the newest rows of each artifact
    are kept, as many as the artifact tasks config says."""

    __tablename__ = "artifact_remakes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # The artifact the remake saved: the one replaced, or the new one.
    artifact_id: Mapped[int] = mapped_column(
        ForeignKey("artifacts.id", ondelete="CASCADE"), index=True
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utc_now)
    # The task that made it, as in its telemetry.
    task_id: Mapped[str] = mapped_column(String)
    # A RemakeSavedAs value.
    saved_as: Mapped[str] = mapped_column(String)
    # The document before the remake. Null for a new artifact.
    document_before: Mapped[str | None] = mapped_column(Text)
    # The document the remake saved. Undo is refused once the artifact's
    # content differs from it.
    document_after: Mapped[str] = mapped_column(Text)
