"""A user's coach artifacts, by the artifacts config.

Each artifact is one document (see document.py). The service saves only
documents that went through build_document(), so every stored artifact plays.
A user starts with no artifacts. Errors are raised as ApiError with the answers
of the artifacts config.

ai_can_read is set only by the user, with set_ai_can_read(). An agent that
creates or remakes an artifact may be shown only ai_readable(): the user's
other artifacts with it on.
"""

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import AppConfig
from app.core.database import utc_now
from app.core.errors import ApiError
from app.models import Artifact, User
from app.services.artifacts.document import (
    ArtifactContent,
    ArtifactDocument,
    build_document,
    read_document,
)


@dataclass(frozen=True)
class Saved:
    artifact: Artifact
    document: ArtifactDocument
    # The document before the change, None for a new artifact.
    before: ArtifactDocument | None
    # What the repair changed or dropped. Empty when nothing was.
    repairs: list[str]


def document_of(artifact: Artifact) -> ArtifactDocument:
    return read_document(artifact.document)


def list_artifacts(db: Session, user: User) -> list[Artifact]:
    """The user's artifacts, newest first."""
    query = (
        select(Artifact)
        .where(Artifact.user_id == user.id)
        .order_by(Artifact.created_at.desc(), Artifact.id.desc())
    )
    return list(db.scalars(query))


def get_artifact(
    db: Session, config: AppConfig, user: User, artifact_id: int
) -> Artifact:
    artifact = db.get(Artifact, artifact_id)
    if artifact is None or artifact.user_id != user.id:
        raise ApiError(config.artifacts.answers.not_found)
    return artifact


def create(
    db: Session, config: AppConfig, user: User, content: ArtifactContent
) -> Saved:
    """Save a new artifact from content, repaired, with ai_can_read at its
    default."""
    built = build_document(
        config.artifacts, content, config.artifacts.ai_can_read_default
    )
    artifact = Artifact(user_id=user.id, document=built.document.to_json())
    db.add(artifact)
    db.commit()
    return Saved(artifact, built.document, None, built.repairs)


def update(
    db: Session,
    config: AppConfig,
    user: User,
    artifact_id: int,
    content: ArtifactContent,
) -> Saved:
    """Replace the artifact's content, repaired. Keeps ai_can_read."""
    artifact = get_artifact(db, config, user, artifact_id)
    before = document_of(artifact)
    built = build_document(config.artifacts, content, before.ai_can_read)
    if built.document != before:
        artifact.document = built.document.to_json()
        artifact.updated_at = utc_now()
        db.commit()
    return Saved(artifact, built.document, before, built.repairs)


def delete(db: Session, config: AppConfig, user: User, artifact_id: int) -> None:
    db.delete(get_artifact(db, config, user, artifact_id))
    db.commit()


def set_ai_can_read(
    db: Session, config: AppConfig, user: User, artifact_id: int, value: bool
) -> Saved:
    artifact = get_artifact(db, config, user, artifact_id)
    before = document_of(artifact)
    after = before.model_copy(update={"ai_can_read": value})
    if after != before:
        artifact.document = after.to_json()
        artifact.updated_at = utc_now()
        db.commit()
    return Saved(artifact, after, before, [])


def ai_readable(
    db: Session, user: User, exclude_id: int | None = None
) -> list[tuple[Artifact, ArtifactDocument]]:
    """The user's artifacts an agent may be shown: those with ai_can_read on,
    other than exclude_id, the artifact being remade."""
    readable = []
    for artifact in list_artifacts(db, user):
        document = document_of(artifact)
        if document.ai_can_read and artifact.id != exclude_id:
            readable.append((artifact, document))
    return readable
