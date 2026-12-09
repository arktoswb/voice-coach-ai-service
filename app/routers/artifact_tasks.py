"""Create or remake an artifact with AI: start a task, then poll it."""

from typing import Any

from fastapi import APIRouter, Request, status
from pydantic import BaseModel, ConfigDict
from sqlalchemy.orm import Session

from app.core.config import AppConfig
from app.core.deps import ArtifactTasksDep, ConfigDep, CurrentUserDep, DbDep
from app.models import Artifact, User
from app.routers.schemas import ArtifactResponse, artifact_response
from app.services.artifacts import service
from app.services.artifacts.service import RemakeSavedAs, Saved
from app.services.artifacts.tasks import (
    ArtifactTask,
    OnFinish,
    OnStart,
    TaskKind,
    TaskStatus,
)
from app.services.telemetry.store import emit

router = APIRouter()


class CreateTaskRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    prompt: str


class RemakeTaskRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    artifact_id: int
    prompt: str


class TaskError(BaseModel):
    code: str
    message: str


class ClientPollingResponse(BaseModel):
    interval_seconds: float
    give_up_after_seconds: float


class TaskResponse(BaseModel):
    task_id: str
    kind: TaskKind
    status: TaskStatus
    prompt: str
    # The artifact to remake. Null for a create.
    artifact_id: int | None
    # Once succeeded, the artifact saved: new for a create, or for a remake
    # whose request no longer fit the artifact, which stays unchanged;
    # replaced for a remake of the artifact itself.
    saved_as: RemakeSavedAs | None
    saved_artifact_id: int | None
    # Once succeeded, the saved artifact as stored now. Null if it was
    # deleted since.
    artifact: ArtifactResponse | None
    # What the repair changed or dropped in the agent's answer.
    repairs: list[str]
    # Set once failed.
    error: TaskError | None
    # While pending, how to poll it. Null once ended.
    client_polling: ClientPollingResponse | None


def _response(
    config: AppConfig, db: Session, user: User, task: ArtifactTask
) -> TaskResponse:
    # Read once: the worker may end the task while this runs. It fills in
    # what the task saved before it changes the status, so a status that says
    # the task ended comes with all of it.
    status = task.status
    succeeded = status is TaskStatus.SUCCEEDED
    ended = status is not TaskStatus.PENDING
    artifact = None
    if succeeded and task.saved_artifact_id is not None:
        stored = db.get(Artifact, task.saved_artifact_id)
        if stored is not None and stored.user_id == user.id:
            artifact = artifact_response(stored, service.document_of(stored))
    error = task.error if ended else None
    return TaskResponse(
        task_id=task.id,
        kind=task.kind,
        status=status,
        prompt=task.prompt,
        artifact_id=task.artifact_id,
        saved_as=task.saved_as if succeeded else None,
        saved_artifact_id=task.saved_artifact_id if succeeded else None,
        artifact=artifact,
        repairs=task.repairs if ended else [],
        error=TaskError(code=error.code, message=error.message) if error else None,
        client_polling=None if ended else _client_polling(config),
    )


def _client_polling(config: AppConfig) -> ClientPollingResponse:
    polling = config.artifact_tasks.client_polling
    return ClientPollingResponse(
        interval_seconds=polling.interval_seconds,
        give_up_after_seconds=polling.give_up_after_seconds,
    )


def _on_start(request: Request) -> OnStart:
    def started(task: ArtifactTask) -> None:
        event_data: dict[str, Any] = {
            "task_id": task.id,
            "prompt": task.prompt,
            "context_artifact_count": task.context_artifact_count,
        }
        if task.artifact_id is not None:
            event_data["artifact_id"] = str(task.artifact_id)
        emit(
            request,
            f"{task.kind.value}_requested",
            user_id=str(task.user_id),
            event_data=event_data,
        )

    return started


def _on_finish(request: Request) -> OnFinish:
    """Emits the events of a finished task. They take their envelope from the
    request that started it."""

    def finished(task: ArtifactTask, status: TaskStatus, saved: Saved | None) -> None:
        user_id = str(task.user_id)
        if saved is not None and saved.before is None:
            emit(
                request,
                "artifact_created",
                user_id=user_id,
                event_data={
                    "artifact_id": str(saved.artifact.id),
                    "origin": "ai",
                    "step_count": len(saved.document.steps),
                    "task_id": task.id,
                },
            )
        elif saved is not None and saved.before != saved.document:
            assert saved.before is not None
            emit(
                request,
                "artifact_updated",
                user_id=user_id,
                event_data={
                    "artifact_id": str(saved.artifact.id),
                    "origin": "ai",
                    "step_count_before": len(saved.before.steps),
                    "step_count_after": len(saved.document.steps),
                    "task_id": task.id,
                },
            )
        event_data: dict[str, Any] = {
            "task_id": task.id,
            "task_status": status.value,
            "duration_ms": task.duration_ms,
        }
        if task.kind is TaskKind.REMAKE:
            event_data["artifact_id"] = str(task.artifact_id)
            if task.saved_as is RemakeSavedAs.NEW:
                event_data["new_artifact_id"] = str(task.saved_artifact_id)
        elif task.saved_artifact_id is not None:
            event_data["artifact_id"] = str(task.saved_artifact_id)
        if task.agent_call_id is not None:
            event_data["agent_call_id"] = str(task.agent_call_id)
        if saved is not None:
            event_data["repair_count"] = len(saved.repairs)
        if task.error is not None:
            event_data["error_code"] = task.error.code
            event_data["error_message"] = task.error.message
        emit(
            request,
            f"{task.kind.value}_finished",
            user_id=user_id,
            event_data=event_data,
        )

    return finished


@router.post("/artifact-tasks/create", status_code=status.HTTP_202_ACCEPTED)
def start_create(
    body: CreateTaskRequest,
    request: Request,
    user: CurrentUserDep,
    db: DbDep,
    tasks: ArtifactTasksDep,
    config: ConfigDep,
) -> TaskResponse:
    """Start creating an artifact from the user's request. Poll the task."""
    task = tasks.start_create(
        db, user, body.prompt, _on_start(request), _on_finish(request)
    )
    return _response(config, db, user, task)


@router.post("/artifact-tasks/remake", status_code=status.HTTP_202_ACCEPTED)
def start_remake(
    body: RemakeTaskRequest,
    request: Request,
    user: CurrentUserDep,
    db: DbDep,
    tasks: ArtifactTasksDep,
    config: ConfigDep,
) -> TaskResponse:
    """Start remaking an artifact as the user asks. Poll the task. While a
    remake of the artifact runs, answers that task instead."""
    task = tasks.start_remake(
        db, user, body.artifact_id, body.prompt, _on_start(request), _on_finish(request)
    )
    return _response(config, db, user, task)


@router.get("/artifact-tasks/{task_id}")
def get_task(
    task_id: str,
    user: CurrentUserDep,
    db: DbDep,
    tasks: ArtifactTasksDep,
    config: ConfigDep,
) -> TaskResponse:
    """A task, to poll until its status is no longer pending."""
    return _response(config, db, user, tasks.get(user, task_id))
