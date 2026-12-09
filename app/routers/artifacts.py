from typing import Any

from fastapi import APIRouter, Request, Response, status
from pydantic import BaseModel, ConfigDict

from app.core.deps import ConfigDep, CurrentUserDep, DbDep
from app.routers.schemas import ArtifactResponse, artifact_response
from app.services.artifacts import service
from app.services.artifacts.document import ArtifactContent
from app.services.artifacts.service import ChangeOrigin, Saved
from app.services.telemetry.store import emit

router = APIRouter()


class AiAccessRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ai_can_read: bool


class ArtifactListResponse(BaseModel):
    artifacts: list[ArtifactResponse]


class SavedArtifactResponse(BaseModel):
    artifact: ArtifactResponse
    # What the service changed or dropped to make the artifact play.
    repairs: list[str]


def _saved(saved: Saved) -> SavedArtifactResponse:
    return SavedArtifactResponse(
        artifact=artifact_response(saved.artifact, saved.document),
        repairs=saved.repairs,
    )


@router.get("/artifacts")
def list_artifacts(user: CurrentUserDep, db: DbDep) -> ArtifactListResponse:
    """The user's artifacts, newest first."""
    return ArtifactListResponse(
        artifacts=[
            artifact_response(a, service.document_of(a))
            for a in service.list_artifacts(db, user)
        ]
    )


@router.get("/artifacts/{artifact_id}")
def get_artifact(
    artifact_id: int, user: CurrentUserDep, config: ConfigDep, db: DbDep
) -> ArtifactResponse:
    artifact = service.get_artifact(db, config, user, artifact_id)
    return artifact_response(artifact, service.document_of(artifact))


@router.post("/artifacts", status_code=status.HTTP_201_CREATED)
def create_artifact(
    body: ArtifactContent,
    request: Request,
    user: CurrentUserDep,
    config: ConfigDep,
    db: DbDep,
) -> SavedArtifactResponse:
    """Create an artifact by hand."""
    saved = service.create(db, config, user, body)
    emit(
        request,
        "artifact_created",
        user_id=str(user.id),
        event_data={
            "artifact_id": str(saved.artifact.id),
            "origin": "manual",
            "step_count": len(saved.document.steps),
        },
    )
    return _saved(saved)


@router.put("/artifacts/{artifact_id}")
def update_artifact(
    artifact_id: int,
    body: ArtifactContent,
    request: Request,
    user: CurrentUserDep,
    config: ConfigDep,
    db: DbDep,
) -> SavedArtifactResponse:
    """Replace the artifact's content. Keeps ai_can_read."""
    saved = service.update(db, config, user, artifact_id, body)
    assert saved.before is not None
    if saved.document != saved.before:
        emit(
            request,
            "artifact_updated",
            user_id=str(user.id),
            event_data={
                "artifact_id": str(artifact_id),
                "origin": "manual",
                "step_count_before": len(saved.before.steps),
                "step_count_after": len(saved.document.steps),
            },
        )
    return _saved(saved)


@router.delete("/artifacts/{artifact_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_artifact(
    artifact_id: int,
    request: Request,
    user: CurrentUserDep,
    config: ConfigDep,
    db: DbDep,
) -> Response:
    service.delete(db, config, user, artifact_id)
    emit(
        request,
        "artifact_deleted",
        user_id=str(user.id),
        event_data={"artifact_id": str(artifact_id)},
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.put("/artifacts/{artifact_id}/ai-access")
def set_ai_access(
    artifact_id: int,
    body: AiAccessRequest,
    request: Request,
    user: CurrentUserDep,
    config: ConfigDep,
    db: DbDep,
) -> ArtifactResponse:
    """Allow or forbid agents that create or remake another artifact to read
    this one."""
    saved = service.set_ai_can_read(db, config, user, artifact_id, body.ai_can_read)
    if saved.document != saved.before:
        emit(
            request,
            "artifact_ai_access_changed",
            user_id=str(user.id),
            event_data={
                "artifact_id": str(artifact_id),
                "ai_can_read": body.ai_can_read,
            },
        )
    return artifact_response(saved.artifact, saved.document)


class UndoResponse(BaseModel):
    # Who made the change undone: manual is an edit by hand, ai a remake.
    undone_origin: ChangeOrigin
    # The artifact with its content put back. Null when undo deleted it: the
    # change undone was a remake that saved it as new.
    artifact: ArtifactResponse | None


@router.post("/artifacts/{artifact_id}/undo")
def undo(
    artifact_id: int,
    request: Request,
    user: CurrentUserDep,
    config: ConfigDep,
    db: DbDep,
) -> UndoResponse:
    """Undo the artifact's newest content change, by hand or by AI."""
    undone = service.undo(db, config, user, artifact_id)
    user_id = str(user.id)
    event_data: dict[str, Any] = {
        "artifact_id": str(artifact_id),
        "undone_origin": undone.origin.value,
    }
    if undone.task_id is not None:
        event_data["task_id"] = undone.task_id
    emit(request, "change_undone", user_id=user_id, event_data=event_data)
    saved = undone.saved
    if saved is None:
        emit(
            request,
            "artifact_deleted",
            user_id=user_id,
            event_data={"artifact_id": str(artifact_id)},
        )
        return UndoResponse(undone_origin=undone.origin, artifact=None)
    if saved.before is not None and saved.document != saved.before:
        emit(
            request,
            "artifact_updated",
            user_id=user_id,
            event_data={
                "artifact_id": str(artifact_id),
                "origin": "undo",
                "step_count_before": len(saved.before.steps),
                "step_count_after": len(saved.document.steps),
            },
        )
    return UndoResponse(
        undone_origin=undone.origin,
        artifact=artifact_response(saved.artifact, saved.document),
    )
