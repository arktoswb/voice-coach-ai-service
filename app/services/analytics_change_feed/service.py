"""The change feed analytics reads, by the change feed config.

The services write a change with each write of an analytics entity (see
recorder.py). Here changes are read in pages, acknowledged and pruned, and the
entities as they are now are served as a snapshot.

A reader keeps one number: the sequence of the last change it applied. It
reads the changes after it, applies them to its current snapshot, and
acknowledges them. Each change has its time, so the reader can also freeze
historical snapshots, such as one per day: a delete changes the current one
only. When changes it has not read were deleted, by age or because it
acknowledged past them, reading answers fell_behind. The reader then rebuilds
its current snapshot: it notes as_of_sequence first, copies every entity page
by page, and reads the feed after as_of_sequence. A row written while it
copied has a change after as_of_sequence, so the copy ends up right.

Errors are raised as ApiError with the answers of the change feed config.
"""

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import delete, func, or_, select
from sqlalchemy.orm import Session

from app.core.config import AppConfig
from app.core.database import utc_now
from app.core.errors import ApiError
from app.models import AnalyticsChange, AnalyticsFeedState
from app.services.analytics_change_feed.recorder import mapper_of, payload, row_id

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ChangePage:
    changes: list[AnalyticsChange]
    # The sequence to read after next: the last change's, or after itself.
    next_after: int
    has_more: bool
    latest_sequence: int


@dataclass(frozen=True)
class SnapshotPage:
    rows: list[dict[str, Any]]
    next_after_id: int
    has_more: bool


def payload_of(change: AnalyticsChange) -> dict[str, Any] | None:
    if change.payload is None:
        return None
    payload: dict[str, Any] = json.loads(change.payload)
    return payload


def _state(db: Session) -> AnalyticsFeedState:
    # Raises when the row is missing or not alone: the migration writes it.
    return db.scalars(select(AnalyticsFeedState)).one()


def _latest(db: Session, state: AnalyticsFeedState) -> int:
    """The highest sequence number given out so far."""
    newest = db.scalar(select(func.max(AnalyticsChange.sequence))) or 0
    return max(newest, state.deleted_through)


def _page_size(config: AppConfig, limit: int | None) -> int:
    page = config.analytics_change_feed.page
    size = page.default_size if limit is None else limit
    if not 1 <= size <= page.max_size:
        raise ApiError(
            config.analytics_change_feed.answers.page_size_invalid,
            max_size=page.max_size,
        )
    return size


def _check_position(
    config: AppConfig, state: AnalyticsFeedState, latest: int, sequence: int
) -> None:
    answers = config.analytics_change_feed.answers
    if sequence > latest:
        raise ApiError(answers.sequence_ahead, latest_sequence=latest)
    if sequence < state.deleted_through:
        raise ApiError(answers.fell_behind, deleted_through=state.deleted_through)


def read(db: Session, config: AppConfig, after: int, limit: int | None) -> ChangePage:
    """The changes after the sequence number after, oldest first."""
    size = _page_size(config, limit)
    state = _state(db)
    latest = _latest(db, state)
    _check_position(config, state, latest, after)
    query = (
        select(AnalyticsChange)
        .where(AnalyticsChange.sequence > after)
        .order_by(AnalyticsChange.sequence)
        .limit(size + 1)
    )
    changes = list(db.scalars(query))
    has_more = len(changes) > size
    changes = changes[:size]
    next_after = changes[-1].sequence if changes else after
    return ChangePage(changes, next_after, has_more, latest)


def acknowledge(
    db: Session, config: AppConfig, through: int, now: datetime | None = None
) -> int:
    """Acknowledge every change up to the sequence number through, and prune.
    Returns how many changes were deleted."""
    state = _state(db)
    latest = _latest(db, state)
    if through > latest:
        raise ApiError(
            config.analytics_change_feed.answers.sequence_ahead, latest_sequence=latest
        )
    state.acknowledged_through = max(state.acknowledged_through, through)
    db.commit()
    return prune(db, config, now)


def prune(db: Session, config: AppConfig, now: datetime | None = None) -> int:
    """Delete the changes the retention rules let go: acknowledged ones older
    than acknowledged_keep_seconds, and any older than max_age_days. Returns
    how many were deleted."""
    retention = config.analytics_change_feed.retention
    now = now or utc_now()
    state = _state(db)
    acknowledged = (AnalyticsChange.sequence <= state.acknowledged_through) & (
        AnalyticsChange.created_at
        <= now - timedelta(seconds=retention.acknowledged_keep_seconds)
    )
    expired = AnalyticsChange.created_at < now - timedelta(days=retention.max_age_days)
    gone = or_(acknowledged, expired)
    count, highest = db.execute(
        select(func.count(), func.max(AnalyticsChange.sequence)).where(gone)
    ).one()
    if not count:
        db.rollback()
        return 0
    unread = db.scalar(
        select(func.count()).where(
            expired, AnalyticsChange.sequence > state.acknowledged_through
        )
    )
    db.execute(delete(AnalyticsChange).where(gone))
    state.deleted_through = max(state.deleted_through, highest)
    db.commit()
    if unread:
        logger.log(
            retention.expired_log_level.number,
            "Deleted %d unacknowledged changes older than %s days: analytics fell "
            "behind and must rebuild from the snapshot",
            unread,
            retention.max_age_days,
        )
    return int(count)


def snapshot_start(db: Session, config: AppConfig) -> tuple[int, list[str]]:
    """The sequence number to read the feed after once the snapshot is copied,
    and the entities to copy."""
    return _latest(db, _state(db)), list(config.analytics_change_feed.entities)


def snapshot_page(
    db: Session, config: AppConfig, entity: str, after_id: int, limit: int | None
) -> SnapshotPage:
    """The entity as it is now: its rows with ids after after_id, by id, each
    with its id and payload as changes give them."""
    size = _page_size(config, limit)
    found = config.analytics_change_feed.entities.get(entity)
    mapper = mapper_of(found.table) if found else None
    if mapper is None:
        raise ApiError(config.analytics_change_feed.answers.entity_unknown)
    key = mapper.primary_key[0]
    query = select(mapper).where(key > after_id).order_by(key).limit(size + 1)
    rows = list(db.scalars(query))
    has_more = len(rows) > size
    page = rows[:size]
    items = [
        {"entity_id": str(row_id(row)), "payload": payload(config, entity, row)}
        for row in page
    ]
    next_after_id = row_id(page[-1]) if page else after_id
    return SnapshotPage(items, next_after_id, has_more)
