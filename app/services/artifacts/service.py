"""A user's coach artifacts, by the artifacts config.

Each artifact is one document (see document.py). The service saves only
documents that went through build_document(), so every stored artifact plays.
A user starts with no artifacts. Errors are raised as ApiError with the answers
of the artifacts config.

Content changes can be undone, newest first, from the artifact's
previous_versions: a stack with one entry per change,
{"origin", "task_id", "document"}. An edit by hand (origin manual) and a
remake (origin ai, with its task) push the document they replaced. A remake
saved as a new artifact starts it with an entry whose document is null:
undoing that entry deletes the artifact. A change of ai_can_read is not
kept, and creating an artifact by hand is undone by deleting it.

A step's image is set by set_step_media(), when an agent drew it, which is a
change by AI like a remake. Content may name only images of the user.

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

from app.core.config import AppConfig, MediaKind
from app.core.database import utc_now
from app.core.errors import ApiError
from app.models import Artifact, User
from app.services.analytics_change_feed.recorder import (
    analytics_payload,
    record_delete,
    record_upsert,
)
from app.services.artifacts.document import (
    ArtifactContent,
    ArtifactDocument,
    StepMedia,
    build_document,
    read_document,
    sent_media_id,
)
from app.services.media.store import kinds_of
from app.services.users.service import lock_existing

logger = logging.getLogger(__name__)

# An entry of previous_versions:
# {"origin": ChangeOrigin, "task_id": str | None, "document": dict | None}.
Versions = list[dict[str, Any]]


class ChangeOrigin(StrEnum):
    """Who made a content change, as in telemetry."""

    MANUAL = "manual"
    AI = "ai"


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


def can_undo(artifact: Artifact) -> bool:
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


def _media_in(
    db: Session, user: User, content: ArtifactContent
) -> dict[str, MediaKind]:
    """The user's images that the content names, with their kinds. Locks the
    user until the transaction ends, so that delete_unused() cannot delete them
    before the content is saved."""
    sent = (sent_media_id(s.get("media")) for s in content.steps if isinstance(s, dict))
    named = {media_id for media_id in sent if media_id is not None}
    if named:
        lock_existing(db, user.id)
    return kinds_of(db, user, named)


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
    """Replace the artifact's content, repaired, keeping the replaced one to
    undo. Keeps ai_can_read."""
    media = _media_in(db, user, content)

    def change(before: ArtifactDocument, versions: Versions) -> Change:
        built = build_document(
            config.artifacts, content, before.ai_can_read, media, before
        )
        if built.document == before:
            return before, built.repairs, None
        entry = _entry(ChangeOrigin.MANUAL, None, before)
        return built.document, built.repairs, _push(config, versions, entry)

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
    an edit the user saved while the agent ran; a change of ai_can_read or of
    the steps' images alone does not count."""

    def change(before: ArtifactDocument, versions: Versions) -> Change:
        unchanged = before.model_copy(update={"ai_can_read": based_on.ai_can_read})
        if unchanged.without_media() != based_on.without_media():
            raise ApiError(config.artifact_tasks.answers.changed_while_remaking)
        built = build_document(
            config.artifacts, content, before.ai_can_read, before=before
        )
        if built.document == before:
            return before, built.repairs, None
        entry = _entry(ChangeOrigin.AI, task_id, before)
        return built.document, built.repairs, _push(config, versions, entry)

    return _change(db, config, user, artifact_id, change)


@dataclass(frozen=True)
class StepPlace:
    """A step as it was in a document, to find it again after edits: steps
    have no ids."""

    index: int
    text: str
    # Of the steps with the same text, which one it is, from 0, and how many
    # there are.
    nth: int
    same: int


def _with_text(document: ArtifactDocument, text: str) -> list[int]:
    return [i for i, step in enumerate(document.steps) if step.text == text]


def step_place(document: ArtifactDocument, index: int) -> StepPlace:
    text = document.steps[index].text
    same = _with_text(document, text)
    return StepPlace(index, text, same.index(index), len(same))


def find_step(document: ArtifactDocument, place: StepPlace) -> int | None:
    """Where the step is now. With as many steps of its text as before, the
    one that is as far down among them; otherwise the closest to where it was.
    None when no step has the text."""
    same = _with_text(document, place.text)
    if len(same) == place.same:
        return same[place.nth]
    return min(same, key=lambda i: abs(i - place.index), default=None)


def set_step_media(
    db: Session,
    config: AppConfig,
    user: User,
    artifact_id: int,
    place: StepPlace,
    media: StepMedia,
    task_id: str,
) -> tuple[Saved, int]:
    """Put an image an agent drew on the step, which may have moved since,
    keeping the document before to undo. Answers the step's position too.
    Raises ApiError when no step has the text any more."""
    positions: list[int] = []

    def change(before: ArtifactDocument, versions: Versions) -> Change:
        index = find_step(before, place)
        if index is None:
            raise ApiError(config.step_media.answers.step_changed)
        positions.append(index)
        steps = list(before.steps)
        steps[index] = steps[index].model_copy(update={"media": media})
        entry = _entry(ChangeOrigin.AI, task_id, before)
        after = before.model_copy(update={"steps": steps})
        return after, [], _push(config, versions, entry)

    saved = _change(db, config, user, artifact_id, change)
    return saved, positions[-1]


def remake_as_new(
    db: Session,
    config: AppConfig,
    user: User,
    content: ArtifactContent,
    task_id: str,
) -> Saved:
    """Save a remake as a new artifact, when the request no longer fits the
    remade one. Like create(), and undoing it deletes the artifact."""
    versions = _push(config, [], _entry(ChangeOrigin.AI, task_id, None))
    return _create(db, config, user, content, versions)


def _create(
    db: Session,
    config: AppConfig,
    user: User,
    content: ArtifactContent,
    versions: Versions,
) -> Saved:
    built = build_document(
        config.artifacts,
        content,
        config.artifacts.ai_can_read_default,
        _media_in(db, user, content),
    )
    artifact = Artifact(
        user_id=user.id,
        document=built.document.to_json(),
        previous_versions=json.dumps(versions),
    )
    db.add(artifact)
    record_upsert(db, config, artifact)
    db.commit()
    return Saved(artifact, built.document, None, built.repairs)


def _entry(
    origin: ChangeOrigin, task_id: str | None, replaced: ArtifactDocument | None
) -> dict[str, Any]:
    document = replaced.model_dump(mode="json") if replaced is not None else None
    return {"origin": origin.value, "task_id": task_id, "document": document}


def _push(config: AppConfig, versions: Versions, entry: dict[str, Any]) -> Versions:
    """versions with entry on top, the oldest dropped past the limit."""
    keep = config.artifacts.undo.steps
    return [*versions, entry][-keep:] if keep else []


@dataclass(frozen=True)
class Undone:
    # Who made the change undone, and its task for a remake.
    origin: ChangeOrigin
    task_id: str | None
    # The artifact's title before the undo.
    title: str
    # The artifact with its content put back. None when undo deleted it.
    saved: Saved | None


def undo(db: Session, config: AppConfig, user: User, artifact_id: int) -> Undone:
    """Undo the artifact's newest content change: put the document it
    replaced back, or delete the artifact if a remake saved it as new. Keeps
    ai_can_read. Raises ApiError when there is no change to undo."""
    nothing = ApiError(config.artifacts.answers.nothing_to_undo)
    artifact = get_artifact(db, config, user, artifact_id)
    db.refresh(artifact)
    versions = versions_of(artifact)
    if not versions:
        raise nothing
    top = versions[-1]
    if top["document"] is None:
        title = document_of(artifact).title
        record_delete(db, config, artifact)
        db.delete(artifact)
        db.commit()
        return Undone(ChangeOrigin(top["origin"]), top["task_id"], title, None)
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
    assert saved.before is not None
    origin, task_id = ChangeOrigin(undone[0]["origin"]), undone[0]["task_id"]
    return Undone(origin, task_id, saved.before.title, saved)


def delete(db: Session, config: AppConfig, user: User, artifact_id: int) -> str:
    """Delete the artifact. Returns its title."""
    artifact = get_artifact(db, config, user, artifact_id)
    title = document_of(artifact).title
    record_delete(db, config, artifact)
    db.delete(artifact)
    db.commit()
    return title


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
    # The write below goes through only if the row is still this one.
    analytics_before = analytics_payload(config, artifact)
    before = read_document(stored)
    after, repairs, versions = change(before, versions_of(artifact))
    new_versions = stored_versions if versions is None else json.dumps(versions)
    if after == before and new_versions == stored_versions:
        db.commit()  # Nothing to save, but _media_in() may have locked the user.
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
    if result.rowcount != 1:  # type: ignore[attr-defined]
        db.rollback()
        return None
    db.refresh(artifact)
    record_upsert(db, config, artifact, analytics_before)
    db.commit()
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
