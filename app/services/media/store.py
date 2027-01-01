"""Images and videos that agents drew, kept in the DB, and the reference images
agents draw from.

The agent core saves everything an agent draws with add_media(), in the
transaction that logs the call, so experiment variants and calls from scripts
have theirs too. It is shown on a step when the step's artifact document
names its id. delete_unused() deletes those no document names.

A reference image is one of those, or one of the default images of the
reference images config. An agent's input names it, and load_reference() reads
it.
"""

import io
import re
import uuid
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum

from PIL import Image
from pydantic import BaseModel, ConfigDict
from sqlalchemy import ColumnElement, delete, or_, select
from sqlalchemy.orm import Session, undefer

from app.core.config import AppConfig, MediaKind
from app.core.database import utc_now
from app.models import Artifact, Media, User
from app.services.media.files import InvalidMediaError, MediaFile
from app.services.media.video import first_frame
from app.services.users.service import lock_existing

_CONTENT_TYPES = {
    MediaKind.IMAGE: "image/webp",
    MediaKind.VIDEO: "video/mp4",
}
_STILL_TYPE = "image/webp"
_MEDIA_ID = re.compile(r"\bm_[0-9a-f]{32}\b")


class OwnerDeletedError(Exception):
    """The user was deleted while the agent drew for them."""


class UnknownReferenceError(ValueError):
    """The input names a reference image that does not exist."""


class ReferenceType(StrEnum):
    # A default image, by its id in the reference images config.
    DEFAULT = "default"
    # An image an agent drew, by its media id.
    MEDIA = "media"


class ImageReference(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    type: ReferenceType
    id: str


@dataclass(frozen=True)
class LoadedReference:
    file: MediaFile
    # It is the first frame of a clip.
    is_clip: bool
    # The character stands relaxed, as in the default images and where clips
    # start. An image of a step shows the step's pose instead.
    at_rest: bool


def _check(data: bytes, kind: MediaKind) -> bytes | None:
    """The first frame of a video as WebP, None for an image. Raises
    InvalidMediaError when data is not of the kind."""
    if kind is MediaKind.VIDEO:
        still = io.BytesIO()
        first_frame(data).save(still, "WEBP", quality=90)
        return still.getvalue()
    try:
        with Image.open(io.BytesIO(data), formats=["WEBP"]) as image:
            image.load()
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError) as error:
        raise InvalidMediaError(f"Not a readable WebP image: {error}") from error
    return None


def add_media(db: Session, data: bytes, kind: MediaKind, user_id: int | None) -> str:
    """Add a row for the image or video, without committing, and answer its id.
    user_id is None only for a drawing that was made for no user. Raises
    InvalidMediaError, and OwnerDeletedError when the user is gone: saved with
    no user, the drawing would outlive the deletion."""
    still = _check(data, kind)
    # Held until the caller commits, so a delete waits and then takes the row.
    if user_id is not None and not lock_existing(db, user_id):
        raise OwnerDeletedError(f"User {user_id} was deleted; the drawing is discarded")
    media_id = f"m_{uuid.uuid4().hex}"
    db.add(
        Media(
            id=media_id,
            user_id=user_id,
            kind=kind.value,
            content_type=_CONTENT_TYPES[kind],
            data=data,
            still=still,
        )
    )
    return media_id


def read_media(db: Session, media_id: str, *, still: bool = False) -> MediaFile | None:
    """The file, or with still the first frame of a video. None for an unknown id."""
    column = Media.still if still else Media.data
    media = db.get(Media, media_id, options=[undefer(column)])
    if media is None:
        return None
    if still and media.still is not None:
        return MediaFile(media.still, _STILL_TYPE)
    return MediaFile(media.data, media.content_type)


def load_reference(
    db: Session, config: AppConfig, reference: ImageReference
) -> LoadedReference:
    """The reference image to draw from: a video's first frame. Raises
    UnknownReferenceError."""
    if reference.type is ReferenceType.MEDIA:
        media = db.get(Media, reference.id)
        found = read_media(db, reference.id, still=True)
        if media is not None and found is not None:
            is_clip = media.kind == MediaKind.VIDEO
            return LoadedReference(found, is_clip=is_clip, at_rest=is_clip)
    else:
        images = config.reference_images
        image = images.find(reference.id)
        if image is not None:
            file = MediaFile(images.path(image).read_bytes(), images.content_type)
            return LoadedReference(file, is_clip=False, at_rest=True)
    raise UnknownReferenceError(f"No {reference.type} reference image {reference.id}")


def kinds_of(db: Session, user: User, media_ids: set[str]) -> dict[str, MediaKind]:
    """The kind of each of media_ids that is the user's."""
    if not media_ids:
        return {}
    rows = db.execute(
        select(Media.id, Media.kind).where(
            Media.user_id == user.id, Media.id.in_(media_ids)
        )
    )
    return {media_id: MediaKind(kind) for media_id, kind in rows}


def delete_unused(db: Session, config: AppConfig, user: User) -> None:
    """Delete the user's images, and those with no user, that are older than
    unused.keep_days and that no artifact of the user names, in its document or
    in a version kept to undo. Commits.

    The user is locked before the documents are read, and so is a save that
    names images before it checks them. So neither works on what the other is
    about to change."""
    oldest = utc_now() - timedelta(days=config.step_media.unused.keep_days)
    owner: ColumnElement[bool] = or_(Media.user_id == user.id, Media.user_id.is_(None))
    old = set(db.scalars(select(Media.id).where(owner, Media.created_at < oldest)))
    # Looked up first, as there is usually nothing to do and so no need to lock.
    if not old or not lock_existing(db, user.id):
        return
    documents = db.execute(
        select(Artifact.document, Artifact.previous_versions).where(
            Artifact.user_id == user.id
        )
    )
    for document, versions in documents:
        old.difference_update(_MEDIA_ID.findall(document))
        old.difference_update(_MEDIA_ID.findall(versions))
    # One at a time: a list of ids could pass SQLite's limit on parameters.
    for media_id in old:
        db.execute(delete(Media).where(Media.id == media_id))
    db.commit()
