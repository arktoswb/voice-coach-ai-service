from datetime import datetime
from typing import Any

from fastapi import APIRouter, Request, Response, status
from pydantic import BaseModel, ConfigDict

from app.core.deps import ConfigDep, CurrentUserDep, DbDep
from app.models import Artifact
from app.services.artifacts import service
from app.services.artifacts.document import ArtifactContent, ArtifactDocument
from app.services.artifacts.service import Saved
from app.services.telemetry.store import emit

router = APIRouter()


class AiAccessRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ai_can_read: bool


class ArtifactResponse(BaseModel):
    id: int
    created_at: datetime
    updated_at: datetime
    # The document, as in integration_docs/COACH_ARTIFACT_SCHEMA.md.
    document: dict[str, Any]


class ArtifactListResponse(BaseModel):
    artifacts: list[ArtifactResponse]


class SavedArtifactResponse(BaseModel):
    artifact: ArtifactResponse
    # What the service changed or dropped to make the artifact play.
    repairs: list[str]


def _response(artifact: Artifact, document: ArtifactDocument) -> ArtifactResponse:
    return ArtifactResponse(
        id=artifact.id,
        created_at=artifact.created_at,
        updated_at=artifact.updated_at,
        document=document.public(),
    )


def _saved(saved: Saved) -> SavedArtifactResponse:
    return SavedArtifactResponse(
        artifact=_response(saved.artifact, saved.document), repairs=saved.repairs
    )


@router.get("/artifacts")
def list_artifacts(user: CurrentUserDep, db: DbDep) -> ArtifactListResponse:
    """The user's artifacts, newest first."""
    return ArtifactListResponse(
        artifacts=[
            _response(a, service.document_of(a))
            for a in service.list_artifacts(db, user)
        ]
    )


@router.get("/artifacts/{artifact_id}")
def get_artifact(
    artifact_id: int, user: CurrentUserDep, config: ConfigDep, db: DbDep
) -> ArtifactResponse:
    artifact = service.get_artifact(db, config, user, artifact_id)
    return _response(artifact, service.document_of(artifact))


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
        data={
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
            data={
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
        data={"artifact_id": str(artifact_id)},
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
            data={"artifact_id": str(artifact_id), "ai_can_read": body.ai_can_read},
        )
    return _response(saved.artifact, saved.document)
