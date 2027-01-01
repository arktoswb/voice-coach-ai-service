"""The reference images offered for a step, best first, by the step media
config: the one a drawing uses when the client names none is the first.

1. The images on the same artifact's steps, the closest step first, the step
   itself included. Of two steps as close, the earlier one.
2. Those on the steps of the user's other artifacts, newest artifact first.
3. The default images, those of the user's theme first.

An image on several steps is offered once, at its best place.
"""

from collections.abc import Iterator
from dataclasses import dataclass
from enum import StrEnum

from sqlalchemy.orm import Session

from app.core.config import AppConfig, MediaKind
from app.core.errors import ApiError
from app.models import Artifact, User
from app.services.artifacts.document import ArtifactDocument
from app.services.artifacts.service import document_of, list_artifacts
from app.services.media.store import ImageReference, ReferenceType


class ReferenceSource(StrEnum):
    THIS_ARTIFACT = "this_artifact"
    OTHER_ARTIFACT = "other_artifact"
    DEFAULT = "default"


@dataclass(frozen=True)
class OfferedReference:
    reference: ImageReference
    source: ReferenceSource
    kind: MediaKind
    # What to show under the image: the step's text, or a default image's name.
    name: str
    # Where the image is. None for a default image.
    artifact_id: int | None = None
    step_index: int | None = None
    # A default image's theme.
    theme: str | None = None


def _on_steps(
    artifact: Artifact, document: ArtifactDocument, source: ReferenceSource
) -> list[OfferedReference]:
    return [
        OfferedReference(
            reference=ImageReference(type=ReferenceType.MEDIA, id=step.media.id),
            source=source,
            kind=step.media.kind,
            name=step.text,
            artifact_id=artifact.id,
            step_index=index,
        )
        for index, step in enumerate(document.steps)
        if step.media is not None
    ]


def _all(
    db: Session, config: AppConfig, user: User, artifact: Artifact, step_index: int
) -> Iterator[OfferedReference]:
    here = _on_steps(artifact, document_of(artifact), ReferenceSource.THIS_ARTIFACT)
    yield from sorted(here, key=lambda o: abs((o.step_index or 0) - step_index))
    for other in list_artifacts(db, user):
        if other.id != artifact.id:
            yield from _on_steps(
                other, document_of(other), ReferenceSource.OTHER_ARTIFACT
            )
    for image in config.reference_images.for_theme(user.theme):
        yield OfferedReference(
            reference=ImageReference(type=ReferenceType.DEFAULT, id=image.id),
            source=ReferenceSource.DEFAULT,
            kind=MediaKind.IMAGE,
            name=image.name,
            theme=image.theme,
        )


def offered(
    db: Session, config: AppConfig, user: User, artifact: Artifact, step_index: int
) -> Iterator[OfferedReference]:
    """Every reference for the step, best first. At least the default ones."""
    seen: set[ImageReference] = set()
    for one in _all(db, config, user, artifact, step_index):
        if one.reference not in seen:
            seen.add(one.reference)
            yield one


def listed(
    db: Session, config: AppConfig, user: User, artifact: Artifact, step_index: int
) -> list[OfferedReference]:
    """offered(), with at most references.max_listed of the user's own."""
    everything = list(offered(db, config, user, artifact, step_index))
    own = [o for o in everything if o.source is not ReferenceSource.DEFAULT]
    default = [o for o in everything if o.source is ReferenceSource.DEFAULT]
    return own[: config.step_media.references.max_listed] + default


def pick(
    db: Session,
    config: AppConfig,
    user: User,
    artifact: Artifact,
    step_index: int,
    chosen: ImageReference | None,
) -> OfferedReference:
    """The chosen reference, or the first one offered. Raises ApiError when
    the chosen one is not offered, as when it is another user's."""
    for one in offered(db, config, user, artifact, step_index):
        if chosen is None or one.reference == chosen:
            return one
    raise ApiError(config.step_media.answers.reference_not_found)
