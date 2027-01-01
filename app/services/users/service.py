"""Users and settings, by the users config.

A user is only a name. Registering or logging in answers with a token, which
the client sends on later calls. token_for() and user_for_token() are the only
code that knows what a token is: today the user's id, since with no password a
token protects nothing. Real auth replaces these two with a signed token.
Errors are raised as ApiError with the answers of the users config.
"""

from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy import update as sa_update
from sqlalchemy.orm import Session

from app.core.config import AppConfig
from app.core.errors import ApiError
from app.models import (
    AgentCall,
    Artifact,
    ContactMessage,
    FeatureRequest,
    Media,
    SessionLog,
    User,
)
from app.services.analytics_change_feed.recorder import (
    analytics_payload,
    record_delete,
    record_upsert,
)

# What happens to a user's rows when the user is deleted, as the foreign keys to
# users say: these go with the user, by ON DELETE CASCADE.
DELETED_WITH_USER: tuple[type[Artifact] | type[SessionLog] | type[Media], ...] = (
    Artifact,
    SessionLog,
    Media,
)
# These stay, with no user, by ON DELETE SET NULL.
KEPT_WITHOUT_USER: tuple[
    type[FeatureRequest] | type[ContactMessage] | type[AgentCall], ...
] = (FeatureRequest, ContactMessage, AgentCall)


@dataclass(frozen=True)
class Settings:
    theme: str
    voice_id: str


def settings_of(user: User) -> Settings:
    return Settings(theme=user.theme, voice_id=user.voice_id)


def list_users(db: Session) -> list[User]:
    return list(db.scalars(select(User).order_by(User.created_at, User.id)))


def token_for(user: User) -> str:
    return str(user.id)


def user_for_token(db: Session, token: str) -> User | None:
    # ASCII digits only, short enough to fit a 64-bit integer.
    if not (token.isascii() and token.isdigit() and len(token) <= 18):
        return None
    return db.get(User, int(token))


def register(db: Session, config: AppConfig, name: str) -> User:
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
    record_upsert(db, config, user)
    db.commit()
    return user


def login(db: Session, config: AppConfig, user_id: int) -> User:
    user = db.get(User, user_id)
    if user is None:
        raise ApiError(config.users.answers.user_not_found)
    return user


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
    analytics_before = analytics_payload(config, user)
    user.theme = theme or user.theme
    user.voice_id = voice_id or user.voice_id
    after = settings_of(user)
    record_upsert(db, config, user, analytics_before)
    db.commit()
    return before, after


def lock_existing(db: Session, user_id: int) -> bool:
    """Whether the user exists, holding SQLite's write lock until the
    transaction ends, so the user cannot be deleted before then."""
    # An update that changes nothing: it takes the lock as it looks.
    locked = db.execute(
        sa_update(User)
        .where(User.id == user_id)
        .values(name_key=User.name_key)
        .execution_options(synchronize_session=False)
    )
    return bool(locked.rowcount == 1)  # type: ignore[attr-defined]


def delete(db: Session, config: AppConfig, user: User) -> None:
    """Delete the user with their artifacts, images and Session Log. Their feature
    requests, contact messages and agent calls stay, with no user."""
    # Locked, so no other request can add a row for the user between the reads
    # below and the delete: it would go without a change in the analytics feed.
    if not lock_existing(db, user.id):
        # Another request deleted the user since this one checked the token.
        raise ApiError(config.users.answers.not_logged_in)
    row: Any  # mypy joins the models to Base, which has no user_id
    for kept in KEPT_WITHOUT_USER:
        for row in db.scalars(select(kept).where(kept.user_id == user.id)).all():
            before = analytics_payload(config, row)
            row.user_id = None
            record_upsert(db, config, row, before)
    for deleted in DELETED_WITH_USER:
        for row in db.scalars(select(deleted).where(deleted.user_id == user.id)):
            record_delete(db, config, row)
    record_delete(db, config, user)
    db.delete(user)
    db.commit()
