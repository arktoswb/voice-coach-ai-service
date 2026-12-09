"""The change feed analytics reads, by the change feed config.

The changes themselves are written with every write (see app/models/change.py).
Here they are read in pages, acknowledged and pruned, and a full snapshot of
the tracked tables is served for a reader that fell behind.

A reader keeps one number: the sequence of the last change it applied. It
reads the changes after it, applies them, and acknowledges them. When changes
it has not read were deleted, by age or because it acknowledged past them,
reading answers fell_behind. The reader then takes a snapshot: it notes
as_of_sequence first, copies every table page by page, and reads the feed
after as_of_sequence. A row written while it copied has a change after
as_of_sequence, so the copy ends up right.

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
from app.models import Change, ChangeFeedState
from app.models.change import STATE_ID, row_payload, tracked_mappers

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ChangePage:
    changes: list[Change]
    # The sequence to read after next: the last change's, or after itself.
    next_after: int
    has_more: bool
    latest_sequence: int


@dataclass(frozen=True)
class SnapshotPage:
    rows: list[dict[str, Any]]
    next_after_id: int
    has_more: bool


def payload_of(change: Change) -> dict[str, Any] | None:
    if change.payload is None:
        return None
    payload: dict[str, Any] = json.loads(change.payload)
    return payload


def _state(db: Session) -> ChangeFeedState:
    state = db.get(ChangeFeedState, STATE_ID)
    assert state is not None, "the migration writes the state row"
    return state


def _latest(db: Session, state: ChangeFeedState) -> int:
    """The highest sequence number given out so far."""
    newest = db.scalar(select(func.max(Change.sequence))) or 0
    return max(newest, state.deleted_through)


def _page_size(config: AppConfig, limit: int | None) -> int:
    page = config.change_feed.page
    size = page.default_size if limit is None else limit
    if not 1 <= size <= page.max_size:
        raise ApiError(
            config.change_feed.answers.page_size_invalid, max_size=page.max_size
        )
    return size


def _check_position(
    config: AppConfig, state: ChangeFeedState, latest: int, sequence: int
) -> None:
    answers = config.change_feed.answers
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
        select(Change)
        .where(Change.sequence > after)
        .order_by(Change.sequence)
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
            config.change_feed.answers.sequence_ahead, latest_sequence=latest
        )
    state.acknowledged_through = max(state.acknowledged_through, through)
    db.commit()
    return prune(db, config, now)


def prune(db: Session, config: AppConfig, now: datetime | None = None) -> int:
    """Delete the changes the retention rules let go: acknowledged ones older
    than acknowledged_keep_seconds, and any older than max_age_days. Returns
    how many were deleted."""
    retention = config.change_feed.retention
    now = now or utc_now()
    state = _state(db)
    acknowledged = (Change.sequence <= state.acknowledged_through) & (
        Change.created_at
        <= now - timedelta(seconds=retention.acknowledged_keep_seconds)
    )
    expired = Change.created_at < now - timedelta(days=retention.max_age_days)
    gone = or_(acknowledged, expired)
    count, highest = db.execute(
        select(func.count(), func.max(Change.sequence)).where(gone)
    ).one()
    if not count:
        db.rollback()
        return 0
    unread = db.scalar(
        select(func.count()).where(
            expired, Change.sequence > state.acknowledged_through
        )
    )
    db.execute(delete(Change).where(gone))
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


def snapshot_start(db: Session) -> tuple[int, list[str]]:
    """The sequence number to read the feed after once the snapshot is copied,
    and the entities to copy."""
    return _latest(db, _state(db)), list(tracked_mappers())


def snapshot_page(
    db: Session, config: AppConfig, entity: str, after_id: int, limit: int | None
) -> SnapshotPage:
    """The entity's rows with ids after after_id, by id, as change payloads
    hold them."""
    size = _page_size(config, limit)
    mapper = tracked_mappers().get(entity)
    if mapper is None:
        raise ApiError(config.change_feed.answers.entity_unknown)
    key = mapper.primary_key[0]
    query = select(mapper).where(key > after_id).order_by(key).limit(size + 1)
    rows = list(db.scalars(query))
    has_more = len(rows) > size
    payloads = [row_payload(row) for row in rows[:size]]
    next_after_id = payloads[-1][key.name] if payloads else after_id
    return SnapshotPage(payloads, next_after_id, has_more)
