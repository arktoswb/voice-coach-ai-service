"""The Session Log, by the session log config: one row per finished coach
session. The client sends a row when the player ends. The service checks the
artifact is the user's and copies its title and the steps done, named by
their index in the artifact, so the row reads well after the artifact changes
or is deleted. Errors are raised as ApiError with the answers
of the session log and artifacts configs.
"""

import json
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import AppConfig
from app.core.errors import ApiError
from app.models import SessionLog, User
from app.services.analytics_change_feed.recorder import record_delete, record_upsert
from app.services.artifacts import service as artifacts


def add(
    db: Session,
    config: AppConfig,
    user: User,
    *,
    artifact_id: int,
    started_at: datetime,
    duration_seconds: int,
    step_indexes: list[int],
) -> SessionLog:
    rules = config.session_log
    limits = rules.limits
    if (
        started_at.tzinfo is None
        or not 0 <= duration_seconds <= limits.max_duration_seconds
        or len(step_indexes) > limits.max_steps_done
    ):
        raise _invalid(config)
    artifact = artifacts.get_artifact(db, config, user, artifact_id)
    document = artifacts.document_of(artifact).public()
    steps = document["steps"]
    if not all(0 <= i < len(steps) for i in step_indexes):
        raise _invalid(config)
    row = SessionLog(
        user_id=user.id,
        artifact_id=artifact.id,
        artifact_title=document["title"],
        started_at=started_at.astimezone(UTC),
        duration_seconds=duration_seconds,
        steps=json.dumps([steps[i] for i in step_indexes]),
    )
    db.add(row)
    record_upsert(db, config, row)
    db.commit()
    return row


def _invalid(config: AppConfig) -> ApiError:
    limits = config.session_log.limits
    return ApiError(
        config.session_log.answers.invalid,
        max_duration_seconds=limits.max_duration_seconds,
        max_steps_done=limits.max_steps_done,
    )


def steps_of(row: SessionLog) -> list[dict[str, Any]]:
    steps: list[dict[str, Any]] = json.loads(row.steps)
    return steps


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
    record_delete(db, config, row)
    db.delete(row)
    db.commit()
