"""The Session Log, by the session log config: entries of any text, which the
user can edit and delete. Errors are raised as ApiError with the answers of
the session log config.
"""

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import AppConfig
from app.core.database import utc_now
from app.core.errors import ApiError
from app.models import SessionLog, User
from app.services.analytics_change_feed.recorder import (
    analytics_payload,
    record_delete,
    record_upsert,
)


def _text(config: AppConfig, text: str) -> str:
    rules = config.session_log
    text = text.strip()
    if not 1 <= len(text) <= rules.text_max_length:
        raise ApiError(rules.answers.text_invalid, max_length=rules.text_max_length)
    return text


def _get(db: Session, config: AppConfig, user: User, entry_id: int) -> SessionLog:
    entry = db.get(SessionLog, entry_id)
    if entry is None or entry.user_id != user.id:
        raise ApiError(config.session_log.answers.not_found)
    return entry


def list_entries(db: Session, user: User) -> list[SessionLog]:
    """The user's Session Log, newest entry first."""
    query = (
        select(SessionLog)
        .where(SessionLog.user_id == user.id)
        .order_by(SessionLog.id.desc())
    )
    return list(db.scalars(query))


def add(db: Session, config: AppConfig, user: User, text: str) -> SessionLog:
    now = utc_now()
    entry = SessionLog(
        user_id=user.id, created_at=now, updated_at=now, text=_text(config, text)
    )
    db.add(entry)
    record_upsert(db, config, entry)
    db.commit()
    return entry


def update(
    db: Session, config: AppConfig, user: User, entry_id: int, text: str
) -> tuple[SessionLog, str]:
    """Replace the entry's text. Returns the entry and its text before."""
    entry = _get(db, config, user, entry_id)
    text = _text(config, text)
    if text == entry.text:
        return entry, text
    text_before = entry.text
    before = analytics_payload(config, entry)
    entry.text = text
    entry.updated_at = utc_now()
    record_upsert(db, config, entry, before)
    db.commit()
    return entry, text_before


def delete(db: Session, config: AppConfig, user: User, entry_id: int) -> None:
    entry = _get(db, config, user, entry_id)
    record_delete(db, config, entry)
    db.delete(entry)
    db.commit()
