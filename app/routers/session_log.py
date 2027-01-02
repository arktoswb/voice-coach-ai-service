from datetime import datetime

from fastapi import APIRouter, Request, Response, status
from pydantic import BaseModel, ConfigDict

from app.core.deps import ConfigDep, CurrentUserDep, DbDep
from app.models import SessionLog
from app.services.records import session_log as service
from app.services.telemetry.store import emit

router = APIRouter()


class SessionLogRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str


class SessionLogResponse(BaseModel):
    id: int
    text: str
    created_at: datetime
    updated_at: datetime


class SessionLogListResponse(BaseModel):
    entries: list[SessionLogResponse]


def _response(entry: SessionLog) -> SessionLogResponse:
    return SessionLogResponse(
        id=entry.id,
        text=entry.text,
        created_at=entry.created_at,
        updated_at=entry.updated_at,
    )


@router.get("/session-log")
def list_entries(user: CurrentUserDep, db: DbDep) -> SessionLogListResponse:
    """The user's Session Log, newest entry first."""
    return SessionLogListResponse(
        entries=[_response(e) for e in service.list_entries(db, user)]
    )


@router.post("/session-log", status_code=status.HTTP_201_CREATED)
def add_entry(
    body: SessionLogRequest,
    request: Request,
    user: CurrentUserDep,
    config: ConfigDep,
    db: DbDep,
) -> SessionLogResponse:
    """Add an entry of any text."""
    entry = service.add(db, config, user, body.text)
    emit(
        request,
        "session_logged",
        user_id=str(user.id),
        event_data={"session_log_id": str(entry.id), "text": entry.text},
    )
    return _response(entry)


@router.put("/session-log/{entry_id}")
def update_entry(
    entry_id: int,
    body: SessionLogRequest,
    request: Request,
    user: CurrentUserDep,
    config: ConfigDep,
    db: DbDep,
) -> SessionLogResponse:
    """Replace the entry's text."""
    entry, text_before = service.update(db, config, user, entry_id, body.text)
    if entry.text != text_before:
        emit(
            request,
            "session_log_updated",
            user_id=str(user.id),
            event_data={
                "session_log_id": str(entry.id),
                "text_before": text_before,
                "text_after": entry.text,
            },
        )
    return _response(entry)


@router.delete("/session-log/{entry_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_entry(
    entry_id: int,
    request: Request,
    user: CurrentUserDep,
    config: ConfigDep,
    db: DbDep,
) -> Response:
    service.delete(db, config, user, entry_id)
    emit(
        request,
        "session_log_deleted",
        user_id=str(user.id),
        event_data={"session_log_id": str(entry_id)},
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)
