"""The Session Log, by the session log config: one row per finished coach
session. The client sends a row when the player ends. The service checks the
artifact is the user's and copies its title, so the row reads well after the
artifact changes or is deleted. Errors are raised as ApiError with the answers
of the session log and artifacts configs.
"""

from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import AppConfig
from app.core.errors import ApiError
from app.models import SessionLog, User
from app.services.artifacts import service as artifacts


def add(
    db: Session,
    config: AppConfig,
    user: User,
    *,
    artifact_id: int,
    started_at: datetime,
    duration_seconds: int,
    steps_done: int,
) -> SessionLog:
    rules = config.session_log
    limits = rules.limits
    if (
        started_at.tzinfo is None
        or not 0 <= duration_seconds <= limits.max_duration_seconds
        or not 0 <= steps_done <= limits.max_steps_done
    ):
        raise ApiError(
            rules.answers.invalid,
            max_duration_seconds=limits.max_duration_seconds,
            max_steps_done=limits.max_steps_done,
        )
    artifact = artifacts.get_artifact(db, config, user, artifact_id)
    row = SessionLog(
        user_id=user.id,
        artifact_id=artifact.id,
        artifact_title=artifacts.document_of(artifact).title,
        started_at=started_at.astimezone(UTC),
        duration_seconds=duration_seconds,
        steps_done=steps_done,
    )
    db.add(row)
    db.commit()
    return row


def list_rows(db: Session, user: User) -> list[SessionLog]:
    """The user's Session Log, newest session first."""
    query = (
        select(SessionLog)
        .where(SessionLog.user_id == user.id)
        .order_by(SessionLog.started_at.desc(), SessionLog.id.desc())
    )
    return list(db.scalars(query))


def delete(db: Session, config: AppConfig, user: User, row_id: int) -> None:
    row = db.get(SessionLog, row_id)
    if row is None or row.user_id != user.id:
        raise ApiError(config.session_log.answers.not_found)
    db.delete(row)
    db.commit()
