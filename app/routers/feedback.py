from datetime import datetime

from fastapi import APIRouter, Request, status
from pydantic import BaseModel, ConfigDict

from app.core.deps import ConfigDep, CurrentUserDep, DbDep, OptionalUserDep
from app.services.records import feedback as service
from app.services.telemetry.store import emit

router = APIRouter()


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class FeatureRequestBody(_Body):
    message: str


class ContactMessageBody(_Body):
    name: str | None = None
    email: str | None = None
    message: str


class SubmittedResponse(BaseModel):
    id: int
    created_at: datetime


@router.post("/feature-requests", status_code=status.HTTP_201_CREATED)
def submit_feature_request(
    body: FeatureRequestBody,
    request: Request,
    user: CurrentUserDep,
    config: ConfigDep,
    db: DbDep,
) -> SubmittedResponse:
    row = service.submit_feature_request(db, config, user, body.message)
    emit(
        request,
        "feature_request_submitted",
        user_id=str(user.id),
        event_data={"feature_request_id": str(row.id), "message": row.message},
    )
    return SubmittedResponse(id=row.id, created_at=row.created_at)


@router.post("/contact-messages", status_code=status.HTTP_201_CREATED)
def submit_contact_message(
    body: ContactMessageBody,
    request: Request,
    user: OptionalUserDep,
    config: ConfigDep,
    db: DbDep,
) -> SubmittedResponse:
    """Send a contact message, logged in or not."""
    row = service.submit_contact_message(
        db, config, user, name=body.name, email=body.email, message=body.message
    )
    emit(
        request,
        "contact_message_submitted",
        user_id=str(user.id) if user else None,
        event_data={"contact_message_id": str(row.id), "message": row.message},
    )
    return SubmittedResponse(id=row.id, created_at=row.created_at)
