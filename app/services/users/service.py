"""Users, login sessions and settings, by the users config.

A user is only a name. Registering or logging in opens a login session, whose
token the client sends until it logs out. Errors are raised as ApiError with
the answers of the users config.
"""

import secrets
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import AppConfig
from app.core.errors import ApiError
from app.models import LoginSession, User


@dataclass(frozen=True)
class Settings:
    theme: str
    voice_id: str


def settings_of(user: User) -> Settings:
    return Settings(theme=user.theme, voice_id=user.voice_id)


def list_users(db: Session) -> list[User]:
    return list(db.scalars(select(User).order_by(User.created_at, User.id)))


def _open_login(db: Session, config: AppConfig, user: User) -> LoginSession:
    token = secrets.token_urlsafe(config.users.login_session.token_bytes)
    login = LoginSession(token=token, user=user)
    db.add(login)
    db.commit()
    return login


def register(db: Session, config: AppConfig, name: str) -> LoginSession:
    """Create a user with the default settings and log them in."""
    rules = config.users.name
    answers = config.users.answers
    name = name.strip()
    if not rules.min_length <= len(name) <= rules.max_length:
        raise ApiError(
            answers.name_invalid,
            min_length=rules.min_length,
            max_length=rules.max_length,
        )
    key = name.casefold()
    if db.scalar(select(User.id).where(User.name_key == key)) is not None:
        raise ApiError(answers.name_taken)
    user = User(
        name=name,
        name_key=key,
        theme=config.users.settings.default_theme,
        voice_id=config.coach_voices.default,
    )
    db.add(user)
    return _open_login(db, config, user)


def login(db: Session, config: AppConfig, user_id: int) -> LoginSession:
    user = db.get(User, user_id)
    if user is None:
        raise ApiError(config.users.answers.user_not_found)
    return _open_login(db, config, user)


def find_login(db: Session, token: str) -> LoginSession | None:
    return db.get(LoginSession, token)


def logout(db: Session, login: LoginSession) -> None:
    db.delete(login)
    db.commit()


def update_settings(
    db: Session,
    config: AppConfig,
    user: User,
    *,
    theme: str | None,
    voice_id: str | None,
) -> tuple[Settings, Settings]:
    """Change the given settings. Returns the settings before and after."""
    answers = config.users.answers
    themes = config.users.settings.themes
    voices = config.coach_voices.ids
    if theme is not None and theme not in themes:
        raise ApiError(answers.theme_unknown, accepted=themes)
    if voice_id is not None and voice_id not in voices:
        raise ApiError(answers.voice_unknown, accepted=voices)
    before = settings_of(user)
    user.theme = theme or user.theme
    user.voice_id = voice_id or user.voice_id
    db.commit()
    return before, settings_of(user)
