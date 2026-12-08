from datetime import datetime

from fastapi import APIRouter, Request, Response, status
from pydantic import BaseModel, ConfigDict

from app.core.deps import ConfigDep, DbDep, LoginDep
from app.models import LoginSession, User
from app.services.telemetry.store import emit
from app.services.users import service
from app.services.users.service import Settings

router = APIRouter()


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RegisterRequest(_Body):
    name: str


class LoginRequest(_Body):
    user_id: int


class SettingsUpdate(_Body):
    theme: str | None = None
    voice_id: str | None = None


class SettingsResponse(BaseModel):
    theme: str
    voice_id: str


class UserSummary(BaseModel):
    id: int
    name: str
    created_at: datetime


class UserListResponse(BaseModel):
    users: list[UserSummary]


class UserResponse(UserSummary):
    settings: SettingsResponse


class LoginResponse(BaseModel):
    token: str
    user: UserResponse


def _summary(user: User) -> UserSummary:
    return UserSummary(id=user.id, name=user.name, created_at=user.created_at)


def _settings(settings: Settings) -> SettingsResponse:
    return SettingsResponse(theme=settings.theme, voice_id=settings.voice_id)


def _login_response(login: LoginSession) -> LoginResponse:
    user = login.user
    return LoginResponse(
        token=login.token,
        user=UserResponse(
            **_summary(user).model_dump(),
            settings=_settings(service.settings_of(user)),
        ),
    )


@router.get("/users")
def list_users(db: DbDep) -> UserListResponse:
    """Every user, oldest first, to pick one to log in as."""
    return UserListResponse(users=[_summary(u) for u in service.list_users(db)])


@router.post("/users", status_code=status.HTTP_201_CREATED)
def register(
    body: RegisterRequest, request: Request, config: ConfigDep, db: DbDep
) -> LoginResponse:
    """Create a user by name and log them in."""
    login = service.register(db, config, body.name)
    emit(request, "user_registered", user_id=str(login.user_id))
    return _login_response(login)


@router.post("/auth/login")
def log_in(
    body: LoginRequest, request: Request, config: ConfigDep, db: DbDep
) -> LoginResponse:
    """Log in as an existing user."""
    login = service.login(db, config, body.user_id)
    emit(request, "user_logged_in", user_id=str(login.user_id))
    return _login_response(login)


@router.post("/auth/logout", status_code=status.HTTP_204_NO_CONTENT)
def log_out(request: Request, login: LoginDep, db: DbDep) -> Response:
    """End the caller's login session. Its token stops working."""
    user_id = str(login.user_id)
    service.logout(db, login)
    emit(request, "user_logged_out", user_id=user_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/users/me/settings")
def get_settings(login: LoginDep) -> SettingsResponse:
    return _settings(service.settings_of(login.user))


@router.patch("/users/me/settings")
def update_settings(
    body: SettingsUpdate,
    request: Request,
    login: LoginDep,
    config: ConfigDep,
    db: DbDep,
) -> SettingsResponse:
    """Change the given settings and keep the others."""
    before, after = service.update_settings(
        db, config, login.user, theme=body.theme, voice_id=body.voice_id
    )
    if before != after:
        emit(
            request,
            "settings_changed",
            user_id=str(login.user_id),
            data={
                "theme_before": before.theme,
                "theme_after": after.theme,
                "voice_id_before": before.voice_id,
                "voice_id_after": after.voice_id,
            },
        )
    return _settings(after)
