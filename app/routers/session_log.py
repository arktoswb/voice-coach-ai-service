from datetime import datetime
from typing import Any

from fastapi import APIRouter, Request, Response, status
from pydantic import BaseModel, ConfigDict

from app.core.deps import ConfigDep, CurrentUserDep, DbDep
from app.models import SessionLog
from app.services.records import session_log as service
from app.services.telemetry.store import emit

router = APIRouter()


class SessionLogRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    artifact_id: int
    started_at: datetime
    duration_seconds: int
    # The steps finished, in the order done, by their index in the artifact's
    # steps. A step done twice is listed twice.
    steps: list[int]


class SessionLogResponse(BaseModel):
    id: int
    artifact_id: int
    artifact_title: str
    started_at: datetime
    duration_seconds: int
    # The steps finished, in the order done, as they were in the artifact.
    steps: list[dict[str, Any]]


class SessionLogListResponse(BaseModel):
    sessions: list[SessionLogResponse]


def _response(row: SessionLog) -> SessionLogResponse:
    return SessionLogResponse(
        id=row.id,
        artifact_id=row.artifact_id,
        artifact_title=row.artifact_title,
        started_at=row.started_at,
        duration_seconds=row.duration_seconds,
        steps=service.steps_of(row),
    )


@router.get("/session-log")
def list_sessions(user: CurrentUserDep, db: DbDep) -> SessionLogListResponse:
    """The user's finished coach sessions, newest first."""
    return SessionLogListResponse(
        sessions=[_response(r) for r in service.list_rows(db, user)]
    )


@router.post("/session-log", status_code=status.HTTP_201_CREATED)
def add_session(
    body: SessionLogRequest,
    request: Request,
    user: CurrentUserDep,
    config: ConfigDep,
    db: DbDep,
) -> SessionLogResponse:
    """Save a finished coach session."""
    row = service.add(
        db,
        config,
        user,
        artifact_id=body.artifact_id,
        started_at=body.started_at,
        duration_seconds=body.duration_seconds,
        step_indexes=body.steps,
    )
    emit(
        request,
        "session_logged",
        user_id=str(user.id),
        event_data={
            "session_log_id": str(row.id),
            "artifact_id": str(row.artifact_id),
            "duration_seconds": row.duration_seconds,
            "steps_done": len(service.steps_of(row)),
        },
    )
    return _response(row)


@router.delete("/session-log/{row_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_session(
    row_id: int,
    request: Request,
    user: CurrentUserDep,
    config: ConfigDep,
    db: DbDep,
) -> Response:
    service.delete(db, config, user, row_id)
    emit(
        request,
        "session_log_deleted",
        user_id=str(user.id),
        event_data={"session_log_id": str(row_id)},
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)
