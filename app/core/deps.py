"""FastAPI dependencies shared by routers."""

from collections.abc import Iterator
from typing import Annotated

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import AppConfig
from app.core.errors import ApiError
from app.models import User
from app.services.artifacts.tasks import ArtifactTasks
from app.services.telemetry.store import TelemetryStore
from app.services.users.service import user_for_token


def get_config(request: Request) -> AppConfig:
    """The config the app loaded at startup."""
    config: AppConfig = request.app.state.config
    return config


ConfigDep = Annotated[AppConfig, Depends(get_config)]


def get_telemetry_store(request: Request) -> TelemetryStore:
    """Where accepted telemetry events are stored."""
    store: TelemetryStore = request.app.state.telemetry_store
    return store


TelemetryStoreDep = Annotated[TelemetryStore, Depends(get_telemetry_store)]


def get_db(request: Request) -> Iterator[Session]:
    """A DB session for one request."""
    factory: sessionmaker[Session] = request.app.state.session_factory
    with factory() as session:
        yield session


DbDep = Annotated[Session, Depends(get_db)]


def get_artifact_tasks(request: Request) -> ArtifactTasks:
    """The tasks that create or remake artifacts with an agent."""
    tasks: ArtifactTasks = request.app.state.artifact_tasks
    return tasks


ArtifactTasksDep = Annotated[ArtifactTasks, Depends(get_artifact_tasks)]

_bearer = HTTPBearer(auto_error=False)


def get_current_user(
    config: ConfigDep,
    db: DbDep,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> User:
    """The logged-in user, from Authorization: Bearer <token>."""
    user = user_for_token(db, credentials.credentials) if credentials else None
    if user is None:
        raise ApiError(config.users.answers.not_logged_in)
    return user


CurrentUserDep = Annotated[User, Depends(get_current_user)]
