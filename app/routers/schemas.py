"""Response models shared by several routers."""

from datetime import datetime
from typing import Any

from pydantic import BaseModel

from app.models import Artifact
from app.services.artifacts import service
from app.services.artifacts.document import ArtifactDocument


class ArtifactResponse(BaseModel):
    id: int
    created_at: datetime
    updated_at: datetime
    # The document, as in integration_docs/COACH_ARTIFACT_SCHEMA.md.
    document: dict[str, Any]
    # Whether POST /artifacts/{id}/undo would undo a change now.
    can_undo: bool


class TaskError(BaseModel):
    code: str
    message: str


class ClientPollingResponse(BaseModel):
    interval_seconds: float
    give_up_after_seconds: float


def artifact_response(
    artifact: Artifact, document: ArtifactDocument
) -> ArtifactResponse:
    return ArtifactResponse(
        id=artifact.id,
        created_at=artifact.created_at,
        updated_at=artifact.updated_at,
        document=document.public(),
        can_undo=service.can_undo(artifact),
    )
