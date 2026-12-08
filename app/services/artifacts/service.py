"""A user's coach artifacts, by the artifacts config.

Each artifact is one document (see document.py). The service saves only
documents that went through build_document(), so every stored artifact plays.
A user starts with no artifacts. Errors are raised as ApiError with the answers
of the artifacts config.

A remake replaces an artifact or saves a new one, and is recorded so it can
be undone, newest first, while the content is still what it saved.

ai_can_read is set only by the user, with set_ai_can_read(). An agent that
creates or remakes an artifact may be shown only ai_readable(): the user's
other artifacts with it on.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy import delete as sa_delete
from sqlalchemy import select
from sqlalchemy import update as sa_update
from sqlalchemy.orm import Session

from app.core.config import AppConfig
from app.core.database import utc_now
from app.core.errors import ApiError
from app.models import Artifact, ArtifactRemake, RemakeSavedAs, User
from app.services.artifacts.document import (
    ArtifactContent,
    ArtifactDocument,
    build_document,
    read_document,
)

logger = logging.getLogger(__name__)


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

    def change(before: ArtifactDocument) -> tuple[ArtifactDocument, list[str]]:
        built = build_document(config.artifacts, content, before.ai_can_read)
        return built.document, built.repairs

    return _change(db, config, user, artifact_id, change)


def same_content(a: ArtifactDocument, b: ArtifactDocument) -> bool:
    """Whether two documents differ at most in ai_can_read."""
    return a.model_copy(update={"ai_can_read": b.ai_can_read}) == b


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
    the agent was given, and record it for undo. Keeps ai_can_read. Raises
    ApiError when the content changed since, so a remake never undoes an edit
    the user saved while the agent ran; a change of ai_can_read alone does not
    count."""

    def change(before: ArtifactDocument) -> tuple[ArtifactDocument, list[str]]:
        if not same_content(before, based_on):
            raise ApiError(config.artifact_tasks.answers.changed_while_remaking)
        built = build_document(config.artifacts, content, before.ai_can_read)
        return built.document, built.repairs

    def record(before: ArtifactDocument, after: ArtifactDocument) -> None:
        _record(db, config, artifact_id, task_id, RemakeSavedAs.REPLACED, before, after)

    return _change(db, config, user, artifact_id, change, record)


def remake_as_new(
    db: Session,
    config: AppConfig,
    user: User,
    content: ArtifactContent,
    task_id: str,
) -> Saved:
    """Save a remake as a new artifact, when the request no longer fits the
    remade one, and record it for undo. Like create()."""
    built = build_document(
        config.artifacts, content, config.artifacts.ai_can_read_default
    )
    artifact = Artifact(user_id=user.id, document=built.document.to_json())
    db.add(artifact)
    db.flush()
    _record(db, config, artifact.id, task_id, RemakeSavedAs.NEW, None, built.document)
    db.commit()
    return Saved(artifact, built.document, None, built.repairs)


def _record(
    db: Session,
    config: AppConfig,
    artifact_id: int,
    task_id: str,
    saved_as: RemakeSavedAs,
    before: ArtifactDocument | None,
    after: ArtifactDocument,
) -> None:
    """Add a saved remake for undo, and drop the artifact's oldest ones past
    the limit. The caller commits, with the save."""
    keep = config.artifact_tasks.undo_steps_per_artifact
    if keep == 0:
        return
    db.add(
        ArtifactRemake(
            artifact_id=artifact_id,
            task_id=task_id,
            saved_as=saved_as,
            document_before=before.to_json() if before is not None else None,
            document_after=after.to_json(),
        )
    )
    db.flush()
    old = db.scalars(
        select(ArtifactRemake.id)
        .where(ArtifactRemake.artifact_id == artifact_id)
        .order_by(ArtifactRemake.id.desc())
        .offset(keep)
    ).all()
    if old:
        db.execute(sa_delete(ArtifactRemake).where(ArtifactRemake.id.in_(old)))


@dataclass(frozen=True)
class Undone:
    artifact_id: int
    saved_as: RemakeSavedAs
    # The remake's task.
    task_id: str
    # The artifact with its content put back. None when undo deleted it.
    saved: Saved | None


def _newest_remakes(db: Session, artifact_ids: list[int]) -> dict[int, ArtifactRemake]:
    rows = db.scalars(
        select(ArtifactRemake)
        .where(ArtifactRemake.artifact_id.in_(artifact_ids))
        .order_by(ArtifactRemake.id.desc())
    )
    newest: dict[int, ArtifactRemake] = {}
    for row in rows:
        newest.setdefault(row.artifact_id, row)
    return newest


def undoable(
    db: Session, artifacts: list[tuple[Artifact, ArtifactDocument]]
) -> set[int]:
    """The ids of the artifacts whose newest remake can be undone: their
    content is still what it saved."""
    newest = _newest_remakes(db, [a.id for a, _ in artifacts])
    return {
        artifact.id
        for artifact, document in artifacts
        if artifact.id in newest
        and same_content(document, read_document(newest[artifact.id].document_after))
    }


def undo_remake(db: Session, config: AppConfig, user: User, artifact_id: int) -> Undone:
    """Undo the artifact's newest remake: put its content back, or delete the
    artifact if the remake saved it as new. Keeps ai_can_read. Raises ApiError
    when there is none, or the content changed since the remake."""
    answers = config.artifact_tasks.answers
    artifact = get_artifact(db, config, user, artifact_id)
    remake_row = _newest_remakes(db, [artifact_id]).get(artifact_id)
    if remake_row is None:
        raise ApiError(answers.nothing_to_undo)
    after = read_document(remake_row.document_after)
    undone = Undone(
        artifact_id, RemakeSavedAs(remake_row.saved_as), remake_row.task_id, None
    )
    if remake_row.document_before is None:
        db.refresh(artifact)
        if not same_content(document_of(artifact), after):
            raise ApiError(answers.undo_conflict)
        # The remake row goes with the artifact.
        db.delete(artifact)
        db.commit()
        return undone
    restored = read_document(remake_row.document_before)

    def change(before: ArtifactDocument) -> tuple[ArtifactDocument, list[str]]:
        if not same_content(before, after):
            raise ApiError(answers.undo_conflict)
        return restored.model_copy(update={"ai_can_read": before.ai_can_read}), []

    def forget(_before: ArtifactDocument, _after: ArtifactDocument) -> None:
        db.delete(remake_row)

    saved = _change(db, config, user, artifact_id, change, forget)
    return Undone(undone.artifact_id, undone.saved_as, undone.task_id, saved)


def delete(db: Session, config: AppConfig, user: User, artifact_id: int) -> None:
    db.delete(get_artifact(db, config, user, artifact_id))
    db.commit()


def set_ai_can_read(
    db: Session, config: AppConfig, user: User, artifact_id: int, value: bool
) -> Saved:
    def change(before: ArtifactDocument) -> tuple[ArtifactDocument, list[str]]:
        return before.model_copy(update={"ai_can_read": value}), []

    return _change(db, config, user, artifact_id, change)


def _change(
    db: Session,
    config: AppConfig,
    user: User,
    artifact_id: int,
    change: Callable[[ArtifactDocument], tuple[ArtifactDocument, list[str]]],
    with_save: Callable[[ArtifactDocument, ArtifactDocument], None] | None = None,
) -> Saved:
    """Apply change to the latest document and save it, unless it changes
    nothing. The write goes through only if the stored document is still the
    one change was given, so two requests at once never undo each other, such
    as a content edit writing back an ai_can_read the user just turned off. On
    a clash it starts once more from the newer document; a second clash fails
    the request. with_save, given the documents before and after, adds what
    is committed with the write, only when it goes through."""
    saved = _try_change(db, config, user, artifact_id, change, with_save)
    if saved is not None:
        return saved
    logger.warning(
        "Artifact %s changed while user %s saved it; retrying", artifact_id, user.id
    )
    saved = _try_change(db, config, user, artifact_id, change, with_save)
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
    change: Callable[[ArtifactDocument], tuple[ArtifactDocument, list[str]]],
    with_save: Callable[[ArtifactDocument, ArtifactDocument], None] | None,
) -> Saved | None:
    """One try of _change(). None when another request saved first."""
    artifact = get_artifact(db, config, user, artifact_id)
    db.refresh(artifact)
    stored = artifact.document
    before = read_document(stored)
    after, repairs = change(before)
    if after == before:
        return Saved(artifact, after, before, repairs)
    result = db.execute(
        sa_update(Artifact)
        .where(Artifact.id == artifact_id, Artifact.document == stored)
        .values(document=after.to_json(), updated_at=utc_now())
    )
    if result.rowcount != 1:  # type: ignore[attr-defined]
        db.rollback()
        return None
    if with_save is not None:
        with_save(before, after)
    db.commit()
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
