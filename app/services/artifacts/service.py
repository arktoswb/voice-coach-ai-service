"""A user's coach artifacts, by the artifacts config.

Each artifact is one document (see document.py). The service saves only
documents that went through build_document(), so every stored artifact plays.
A user starts with no artifacts. Errors are raised as ApiError with the answers
of the artifacts config.

A remake replaces an artifact or saves a new one. Either can be undone,
newest first, from the artifact's previous_versions: a stack with one entry
per remake, {"task_id", "document"}. A replacing remake pushes the document it
replaced; a remake saved as new starts the new artifact with an entry whose
document is null, and undoing that entry deletes the artifact. A content edit
by hand clears the stack, so undo never throws an edit away. A change of
ai_can_read keeps it.

ai_can_read is set only by the user, with set_ai_can_read(). An agent that
creates or remakes an artifact may be shown only ai_readable(): the user's
other artifacts with it on.
"""

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from sqlalchemy import select
from sqlalchemy import update as sa_update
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

logger = logging.getLogger(__name__)

# An entry of previous_versions: {"task_id": str, "document": dict | None}.
Versions = list[dict[str, Any]]


class RemakeSavedAs(StrEnum):
    """How a remake was saved."""

    # The artifact's content was replaced.
    REPLACED = "replaced"
    # The request no longer fit the artifact, so a new one was saved and the
    # remade one kept unchanged.
    NEW = "new"


@dataclass(frozen=True)
class Saved:
    artifact: Artifact
    document: ArtifactDocument
    # The document before the change, None for a new artifact.
    before: ArtifactDocument | None
    # What the repair changed or dropped. Empty when nothing was.
    repairs: list[str]


# What a change of a stored artifact returns: the new document, the repairs,
# and the new previous_versions, or None to keep them.
Change = tuple[ArtifactDocument, list[str], Versions | None]


def document_of(artifact: Artifact) -> ArtifactDocument:
    return read_document(artifact.document)


def versions_of(artifact: Artifact) -> Versions:
    versions: Versions = json.loads(artifact.previous_versions)
    return versions


def can_undo_remake(artifact: Artifact) -> bool:
    return bool(versions_of(artifact))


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
    return _create(db, config, user, content, [])


def update(
    db: Session,
    config: AppConfig,
    user: User,
    artifact_id: int,
    content: ArtifactContent,
) -> Saved:
    """Replace the artifact's content, repaired. Keeps ai_can_read. A change
    clears the remakes to undo."""

    def change(before: ArtifactDocument, versions: Versions) -> Change:
        built = build_document(config.artifacts, content, before.ai_can_read)
        changed = built.document != before
        return built.document, built.repairs, [] if changed else None

    return _change(db, config, user, artifact_id, change)


def remake(
    db: Session,
    config: AppConfig,
    user: User,
    artifact_id: int,
    content: ArtifactContent,
    based_on: ArtifactDocument,
    task_id: str,
) -> Saved:
    """Replace the artifact's content with a remake of based_on, the document
    the agent was given, keeping the replaced one to undo. Keeps ai_can_read.
    Raises ApiError when the content changed since, so a remake never undoes
    an edit the user saved while the agent ran; a change of ai_can_read alone
    does not count."""

    def change(before: ArtifactDocument, versions: Versions) -> Change:
        unchanged = before.model_copy(update={"ai_can_read": based_on.ai_can_read})
        if unchanged != based_on:
            raise ApiError(config.artifact_tasks.answers.changed_while_remaking)
        built = build_document(config.artifacts, content, before.ai_can_read)
        entry = {"task_id": task_id, "document": before.model_dump(mode="json")}
        return built.document, built.repairs, _push(config, versions, entry)

    return _change(db, config, user, artifact_id, change)


def remake_as_new(
    db: Session,
    config: AppConfig,
    user: User,
    content: ArtifactContent,
    task_id: str,
) -> Saved:
    """Save a remake as a new artifact, when the request no longer fits the
    remade one. Like create(), and undoing it deletes the artifact."""
    versions = _push(config, [], {"task_id": task_id, "document": None})
    return _create(db, config, user, content, versions)


def _create(
    db: Session,
    config: AppConfig,
    user: User,
    content: ArtifactContent,
    versions: Versions,
) -> Saved:
    built = build_document(
        config.artifacts, content, config.artifacts.ai_can_read_default
    )
    artifact = Artifact(
        user_id=user.id,
        document=built.document.to_json(),
        previous_versions=json.dumps(versions),
    )
    db.add(artifact)
    db.commit()
    return Saved(artifact, built.document, None, built.repairs)


def _push(config: AppConfig, versions: Versions, entry: dict[str, Any]) -> Versions:
    """versions with entry on top, the oldest dropped past the limit."""
    keep = config.artifact_tasks.undo_steps_per_artifact
    return [*versions, entry][-keep:] if keep else []


@dataclass(frozen=True)
class Undone:
    saved_as: RemakeSavedAs
    # The remake's task.
    task_id: str
    # The artifact with its content put back. None when undo deleted it.
    saved: Saved | None


def undo_remake(db: Session, config: AppConfig, user: User, artifact_id: int) -> Undone:
    """Undo the artifact's newest remake: put the document it replaced back,
    or delete the artifact if the remake saved it as new. Keeps ai_can_read.
    Raises ApiError when there is no remake to undo."""
    nothing = ApiError(config.artifact_tasks.answers.nothing_to_undo)
    artifact = get_artifact(db, config, user, artifact_id)
    db.refresh(artifact)
    versions = versions_of(artifact)
    if not versions:
        raise nothing
    top = versions[-1]
    if top["document"] is None:
        db.delete(artifact)
        db.commit()
        return Undone(RemakeSavedAs.NEW, top["task_id"], None)
    undone: list[dict[str, Any]] = []

    def change(before: ArtifactDocument, current: Versions) -> Change:
        # Read again on a retry: another request may have changed them.
        if not current or current[-1]["document"] is None:
            raise nothing
        undone[:] = [current[-1]]
        restored = ArtifactDocument.model_validate(current[-1]["document"])
        restored = restored.model_copy(update={"ai_can_read": before.ai_can_read})
        return restored, [], current[:-1]

    saved = _change(db, config, user, artifact_id, change)
    return Undone(RemakeSavedAs.REPLACED, undone[0]["task_id"], saved)


def delete(db: Session, config: AppConfig, user: User, artifact_id: int) -> None:
    db.delete(get_artifact(db, config, user, artifact_id))
    db.commit()


def set_ai_can_read(
    db: Session, config: AppConfig, user: User, artifact_id: int, value: bool
) -> Saved:
    def change(before: ArtifactDocument, versions: Versions) -> Change:
        return before.model_copy(update={"ai_can_read": value}), [], None

    return _change(db, config, user, artifact_id, change)


def _change(
    db: Session,
    config: AppConfig,
    user: User,
    artifact_id: int,
    change: Callable[[ArtifactDocument, Versions], Change],
) -> Saved:
    """Apply change to the latest document and previous_versions and save
    them, unless they stay the same. The write goes through only if the
    stored ones are still those change was given, so two requests at once
    never undo each other, such as a content edit writing back an ai_can_read
    the user just turned off. On a clash it starts once more from the newer
    ones; a second clash fails the request."""
    saved = _try_change(db, config, user, artifact_id, change)
    if saved is not None:
        return saved
    logger.warning(
        "Artifact %s changed while user %s saved it; retrying", artifact_id, user.id
    )
    saved = _try_change(db, config, user, artifact_id, change)
    if saved is not None:
        return saved
    # ERROR, not lower: the user's change was not saved, and two clashes in a
    # row point at a client that saves in a loop. Lowering it would hide that
    # from the error tracker.
    logger.error(
        "Artifact %s changed twice while user %s saved it; change refused",
        artifact_id,
        user.id,
    )
    raise ApiError(config.artifacts.answers.write_conflict)


def _try_change(
    db: Session,
    config: AppConfig,
    user: User,
    artifact_id: int,
    change: Callable[[ArtifactDocument, Versions], Change],
) -> Saved | None:
    """One try of _change(). None when another request saved first."""
    artifact = get_artifact(db, config, user, artifact_id)
    db.refresh(artifact)
    stored, stored_versions = artifact.document, artifact.previous_versions
    before = read_document(stored)
    after, repairs, versions = change(before, versions_of(artifact))
    new_versions = stored_versions if versions is None else json.dumps(versions)
    if after == before and new_versions == stored_versions:
        return Saved(artifact, after, before, repairs)
    values: dict[str, Any] = {"previous_versions": new_versions}
    if after != before:
        values |= {"document": after.to_json(), "updated_at": utc_now()}
    result = db.execute(
        sa_update(Artifact)
        .where(
            Artifact.id == artifact_id,
            Artifact.document == stored,
            Artifact.previous_versions == stored_versions,
        )
        .values(**values)
    )
    db.commit()
    if result.rowcount != 1:  # type: ignore[attr-defined]
        return None
    db.refresh(artifact)
    return Saved(artifact, after, before, repairs)


def ai_readable(
    db: Session, user: User, exclude_id: int | None = None, limit: int | None = None
) -> list[tuple[Artifact, ArtifactDocument]]:
    """The user's artifacts an agent may be shown: those with ai_can_read on,
    other than exclude_id, the artifact being remade. Newest first, at most
    limit of them."""
    readable: list[tuple[Artifact, ArtifactDocument]] = []
    for artifact in list_artifacts(db, user):
        if limit is not None and len(readable) >= limit:
            break
        document = document_of(artifact)
        if document.ai_can_read and artifact.id != exclude_id:
            readable.append((artifact, document))
    return readable
