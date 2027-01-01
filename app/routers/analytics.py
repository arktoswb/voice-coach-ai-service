"""The change feed for analytics. Every call needs the analytics key. See
integration_docs/API_ANALYTICS.md."""

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel

from app.core.deps import ConfigDep, DbDep, require_analytics_key
from app.models import AnalyticsChangeOperation
from app.services.analytics_change_feed import service

router = APIRouter(dependencies=[Depends(require_analytics_key)])


class ChangeOut(BaseModel):
    sequence: int
    entity: str
    # The row's id, or a telemetry event's event_id.
    entity_id: str
    operation: AnalyticsChangeOperation
    # The row after the write. Null for a delete.
    payload: dict[str, Any] | None
    time: datetime


class ChangesResponse(BaseModel):
    changes: list[ChangeOut]
    next_after: int
    has_more: bool
    latest_sequence: int


@router.get("/analytics/changes", response_model=ChangesResponse)
def read_changes(
    config: ConfigDep,
    db: DbDep,
    after: int = Query(ge=0),
    limit: int | None = None,
) -> ChangesResponse:
    """The changes after the sequence number after, oldest first."""
    page = service.read(db, config, after, limit)
    return ChangesResponse(
        changes=[
            ChangeOut(
                sequence=c.sequence,
                entity=c.entity,
                entity_id=c.entity_id,
                operation=AnalyticsChangeOperation(c.operation),
                payload=service.payload_of(c),
                time=c.created_at,
            )
            for c in page.changes
        ],
        next_after=page.next_after,
        has_more=page.has_more,
        latest_sequence=page.latest_sequence,
    )


class AcknowledgeRequest(BaseModel):
    through: int


class AcknowledgeResponse(BaseModel):
    # The stored checkpoint, which may be higher than through.
    acknowledged_through: int
    deleted: int


@router.post("/analytics/changes/acknowledge", response_model=AcknowledgeResponse)
def acknowledge(
    body: AcknowledgeRequest, config: ConfigDep, db: DbDep
) -> AcknowledgeResponse:
    """Acknowledge the changes up to through, which may delete them."""
    done = service.acknowledge(db, config, body.through)
    return AcknowledgeResponse(
        acknowledged_through=done.acknowledged_through, deleted=done.deleted
    )


class SnapshotResponse(BaseModel):
    # The snapshot includes every change through this sequence.
    snapshot_through: int
    # Changes through this sequence are deleted: read the feed after it.
    deleted_through: int
    entities: list[str]


@router.get("/analytics/snapshot", response_model=SnapshotResponse)
def snapshot(config: ConfigDep, db: DbDep) -> SnapshotResponse:
    """Where the snapshot stands in the feed, where to read after copying it,
    and what to copy."""
    start = service.snapshot_start(db, config)
    return SnapshotResponse(
        snapshot_through=start.snapshot_through,
        deleted_through=start.deleted_through,
        entities=start.entities,
    )


class SnapshotRow(BaseModel):
    entity_id: str
    payload: dict[str, Any]


class SnapshotPageResponse(BaseModel):
    entity: str
    rows: list[SnapshotRow]
    next_after_id: int
    has_more: bool


@router.get("/analytics/snapshot/{entity}", response_model=SnapshotPageResponse)
def snapshot_rows(
    entity: str,
    config: ConfigDep,
    db: DbDep,
    after_id: int = Query(default=0, ge=0),
    limit: int | None = None,
    user_id: int | None = None,
) -> SnapshotPageResponse:
    """A page of the entity's rows, by id: everyone's, or one user's."""
    page = service.snapshot_page(db, config, entity, after_id, limit, user_id)
    return SnapshotPageResponse(
        entity=entity,
        rows=[SnapshotRow(**row) for row in page.rows],
        next_after_id=page.next_after_id,
        has_more=page.has_more,
    )
