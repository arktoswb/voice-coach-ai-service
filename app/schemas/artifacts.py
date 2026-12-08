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
    # Whether POST /artifacts/{id}/undo-remake would undo a remake now.
    can_undo_remake: bool


def artifact_response(
    artifact: Artifact, document: ArtifactDocument
) -> ArtifactResponse:
    return ArtifactResponse(
        id=artifact.id,
        created_at=artifact.created_at,
        updated_at=artifact.updated_at,
        document=document.public(),
        can_undo_remake=service.can_undo_remake(artifact),
    )
