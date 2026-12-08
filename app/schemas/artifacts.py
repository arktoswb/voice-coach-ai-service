from datetime import datetime
from typing import Any

from pydantic import BaseModel
from sqlalchemy.orm import Session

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


def artifact_responses(
    db: Session, artifacts: list[tuple[Artifact, ArtifactDocument]]
) -> list[ArtifactResponse]:
    undoable = service.undoable(db, artifacts)
    return [
        ArtifactResponse(
            id=artifact.id,
            created_at=artifact.created_at,
            updated_at=artifact.updated_at,
            document=document.public(),
            can_undo_remake=artifact.id in undoable,
        )
        for artifact, document in artifacts
    ]


def artifact_response(
    db: Session, artifact: Artifact, document: ArtifactDocument
) -> ArtifactResponse:
    [response] = artifact_responses(db, [(artifact, document)])
    return response
