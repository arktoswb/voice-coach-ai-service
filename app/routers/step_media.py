"""Images and videos of steps: the reference images to pick from, the tasks that
draw, and the images themselves."""

from typing import Annotated, Any

from fastapi import APIRouter, Header, Request, Response, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy.orm import Session

from app.core.config import AppConfig, MediaKind
from app.core.deps import ConfigDep, CurrentUserDep, DbDep, StepMediaTasksDep
from app.core.errors import ApiError
from app.core.ranges import ranged_response
from app.models import Artifact, User
from app.routers.schemas import (
    ArtifactResponse,
    ClientPollingResponse,
    TaskError,
    artifact_response,
)
from app.services.artifacts import service
from app.services.artifacts.document import StepMedia
from app.services.artifacts.service import Saved
from app.services.artifacts.tasks import TaskStatus
from app.services.media.store import ImageReference, ReferenceType, read_media
from app.services.step_media.references import (
    OfferedReference,
    ReferenceSource,
    listed,
)
from app.services.step_media.tasks import OnFinish, OnStart, StepMediaTask
from app.services.telemetry.store import emit

router = APIRouter()

# Which part of a file to answer, as browsers ask for videos.
RangeHeader = Annotated[str | None, Header()]


class ReferenceResponse(BaseModel):
    # Sent back as reference to draw with this one.
    reference: ImageReference
    source: ReferenceSource
    kind: MediaKind
    # The step's text, or a default image's name.
    name: str
    # Path of the still image to show, which is what the agent is given.
    still_url: str
    # Set for an image on a step.
    artifact_id: int | None
    step_index: int | None
    # Set for a default image.
    theme: str | None


class ReferencesResponse(BaseModel):
    # Best first: the first is used when a task names none.
    references: list[ReferenceResponse]


class StepMediaTaskRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    artifact_id: int
    # The step's position, from 0, and its text as saved, which must match.
    step_index: int
    step_text: str
    kind: MediaKind
    # One of the references offered. Null for the first.
    reference: ImageReference | None = None


class StepMediaTaskResponse(BaseModel):
    task_id: str
    status: TaskStatus
    artifact_id: int
    # As asked. saved_step_index is where the step was when the image was put
    # on it, once succeeded.
    step_index: int
    step_text: str
    kind: MediaKind
    reference: ReferenceResponse
    saved_step_index: int | None
    media: StepMedia | None
    # Once succeeded, the artifact as stored now. Null if it was deleted since.
    artifact: ArtifactResponse | None
    # Set once failed.
    error: TaskError | None
    # While pending, how to poll it. Null once ended.
    client_polling: ClientPollingResponse | None


def _reference(offered: OfferedReference) -> ReferenceResponse:
    reference = offered.reference
    return ReferenceResponse(
        reference=reference,
        source=offered.source,
        kind=offered.kind,
        name=offered.name,
        still_url=(
            f"/reference-images/{reference.id}"
            if reference.type is ReferenceType.DEFAULT
            else f"/media/{reference.id}/still"
        ),
        artifact_id=offered.artifact_id,
        step_index=offered.step_index,
        theme=offered.theme,
    )


def _response(
    config: AppConfig, db: Session, user: User, task: StepMediaTask
) -> StepMediaTaskResponse:
    # Read once: the worker may end the task while this runs, and fills in
    # the rest before it changes the status.
    status = task.status
    succeeded = status is TaskStatus.SUCCEEDED
    ended = status is not TaskStatus.PENDING
    artifact = None
    if succeeded:
        stored = db.get(Artifact, task.artifact_id)
        if stored is not None and stored.user_id == user.id:
            artifact = artifact_response(stored, service.document_of(stored))
    error = task.error if ended else None
    polling = config.step_media.client_polling
    return StepMediaTaskResponse(
        task_id=task.id,
        status=status,
        artifact_id=task.artifact_id,
        step_index=task.step_index,
        step_text=task.step_text,
        kind=task.kind,
        reference=_reference(task.reference),
        saved_step_index=task.saved_step_index if succeeded else None,
        media=task.media if succeeded else None,
        artifact=artifact,
        error=TaskError(code=error.code, message=error.message) if error else None,
        client_polling=None
        if ended
        else ClientPollingResponse(
            interval_seconds=polling.interval_seconds,
            give_up_after_seconds=polling.give_up_after_seconds,
        ),
    )


def _on_start(request: Request) -> OnStart:
    def started(task: StepMediaTask) -> None:
        emit(
            request,
            "step_media_requested",
            user_id=str(task.user_id),
            event_data={
                "task_id": task.id,
                "artifact_id": str(task.artifact_id),
                "step_index": task.step_index,
                "kind": task.kind.value,
                "reference_source": task.reference.source.value,
                "reference_id": task.reference.reference.id,
                "reference_chosen": task.reference_chosen,
            },
        )

    return started


def _on_finish(request: Request) -> OnFinish:
    """Emits the events of a finished task. They take their envelope from the
    request that started it."""

    def finished(task: StepMediaTask, status: TaskStatus, saved: Saved | None) -> None:
        user_id = str(task.user_id)
        if saved is not None and saved.before is not None:
            emit(
                request,
                "artifact_updated",
                user_id=user_id,
                event_data={
                    "artifact_id": str(task.artifact_id),
                    "origin": "ai",
                    "step_count_before": len(saved.before.steps),
                    "step_count_after": len(saved.document.steps),
                    "task_id": task.id,
                },
            )
        event_data: dict[str, Any] = {
            "task_id": task.id,
            "artifact_id": str(task.artifact_id),
            "kind": task.kind.value,
            "task_status": status.value,
            "duration_ms": task.duration_ms,
        }
        if task.media is not None:
            event_data["media_id"] = task.media.id
        if task.agent_call_id is not None:
            event_data["agent_call_id"] = str(task.agent_call_id)
        if task.error is not None:
            event_data["error_code"] = task.error.code
            event_data["error_message"] = task.error.message
        emit(request, "step_media_finished", user_id=user_id, event_data=event_data)

    return finished


@router.get("/artifacts/{artifact_id}/steps/{step_index}/references")
def list_references(
    artifact_id: int,
    step_index: int,
    user: CurrentUserDep,
    config: ConfigDep,
    db: DbDep,
) -> ReferencesResponse:
    """The reference images to draw the step with, best first."""
    artifact = service.get_artifact(db, config, user, artifact_id)
    if not 0 <= step_index < len(service.document_of(artifact).steps):
        raise ApiError(config.step_media.answers.step_not_found)
    return ReferencesResponse(
        references=[
            _reference(o) for o in listed(db, config, user, artifact, step_index)
        ]
    )


@router.post("/step-media-tasks", status_code=status.HTTP_202_ACCEPTED)
def start_task(
    body: StepMediaTaskRequest,
    request: Request,
    user: CurrentUserDep,
    db: DbDep,
    tasks: StepMediaTasksDep,
    config: ConfigDep,
) -> StepMediaTaskResponse:
    """Start drawing one step. Poll the task. While one draws the step,
    answers that task instead."""
    task = tasks.start(
        db,
        user,
        body.artifact_id,
        body.step_index,
        body.step_text,
        body.kind,
        body.reference,
        _on_start(request),
        _on_finish(request),
    )
    return _response(config, db, user, task)


@router.get("/step-media-tasks/{task_id}")
def get_task(
    task_id: str,
    user: CurrentUserDep,
    db: DbDep,
    tasks: StepMediaTasksDep,
    config: ConfigDep,
) -> StepMediaTaskResponse:
    """A task, to poll until its status is no longer pending."""
    return _response(config, db, user, tasks.get(user, task_id))


# The images. No version header and no login, so a page can show them with a
# plain img element: a media id cannot be guessed.


def _media(
    config: AppConfig, db: Session, media_id: str, still: bool, range: str | None
) -> Response:
    image = read_media(db, media_id, still=still)
    if image is None:
        raise ApiError(config.step_media.answers.not_found)
    cache = {"Cache-Control": config.step_media.serving.cache_control}
    return ranged_response(image.data, image.content_type, range, cache)


@router.get("/media/{media_id}", response_class=Response)
def get_media(
    media_id: str, config: ConfigDep, db: DbDep, range: RangeHeader = None
) -> Response:
    """An image or video of a step, or a range of it."""
    return _media(config, db, media_id, still=False, range=range)


@router.get("/media/{media_id}/still", response_class=Response)
def get_still(media_id: str, config: ConfigDep, db: DbDep) -> Response:
    """The first frame of a video, or the image itself."""
    return _media(config, db, media_id, still=True, range=None)


@router.get("/reference-images/{image_id}", response_class=FileResponse)
def get_reference_image(image_id: str, config: ConfigDep) -> FileResponse:
    """A default reference image. Its file can change, so browsers check."""
    images = config.reference_images
    image = images.find(image_id)
    if image is None:
        raise ApiError(config.step_media.answers.not_found)
    return FileResponse(
        images.path(image),
        media_type=images.content_type,
        headers={"Cache-Control": "no-cache"},
    )
