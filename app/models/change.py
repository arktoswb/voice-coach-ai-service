"""The change feed's tables, and the hook that fills the change table.

Every write to a tracked table, which is every table but the two below, also
writes a change row in the same transaction: an upsert with the row as it is
after the write, or a delete with only the id. Analytics copies the tables by
reading the changes in sequence order (see app/services/change_feed/).

Writes through the ORM (db.add, changing an attribute, db.delete) are recorded
by the after_flush hook here, in every session. A write made with a Core
statement, such as update(Artifact), is refused unless the caller records the
change itself with record_upsert() or record_delete() and marks the statement
with CHANGE_RECORDED. A delete that the DB cascades, such as a user's
artifacts with ON DELETE CASCADE, is not seen by the ORM: code that deletes a
row other rows cascade from records their deletes itself, before it.

Sequence numbers are in commit order because SQLite runs one write
transaction at a time. A DB that commits writes in parallel needs another way
to keep the reader from passing a change that commits late.
"""

import json
from datetime import datetime
from enum import StrEnum
from typing import Any, cast

from sqlalchemy import Integer, String, Table, Text, event, insert, inspect
from sqlalchemy.orm import Mapped, Mapper, ORMExecuteState, Session, mapped_column

from app.core.database import Base, UTCDateTime, utc_now


class ChangeOperation(StrEnum):
    UPSERT = "upsert"
    DELETE = "delete"


class Change(Base):
    """One write to a tracked table."""

    __tablename__ = "changes"
    # Sequence numbers are never reused after the changes are deleted, so a
    # reader's position stays valid.
    __table_args__ = {"sqlite_autoincrement": True}

    sequence: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
    # The table written.
    entity: Mapped[str] = mapped_column(String)
    entity_id: Mapped[int] = mapped_column(Integer)
    # A ChangeOperation value.
    operation: Mapped[str] = mapped_column(String)
    # The row after the write as JSON, as row_payload() makes it. Null for a
    # delete.
    payload: Mapped[str | None] = mapped_column(Text)


class ChangeFeedState(Base):
    """The feed's one row of state."""

    __tablename__ = "change_feed_state"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # The highest sequence number deleted, or taken by rows that existed
    # before the feed. A reader whose position is below it missed changes.
    deleted_through: Mapped[int] = mapped_column(Integer)
    # The highest sequence number the reader acknowledged.
    acknowledged_through: Mapped[int] = mapped_column(Integer)


STATE_ID = 1
UNTRACKED_TABLES = frozenset({Change.__tablename__, ChangeFeedState.__tablename__})

# Execution options of a Core write whose changes the caller records itself.
CHANGE_RECORDED = {"change_recorded": True}

# info key of a Text column that holds JSON, which payloads hold parsed.
JSON_TEXT = "json_text"


def table_name(mapper: Mapper[Any]) -> str:
    return cast(Table, mapper.local_table).name


def tracked_mappers() -> dict[str, Mapper[Any]]:
    """Each tracked table's name, which is its entity name in the feed, and its
    model."""
    return {
        table_name(mapper): mapper
        for mapper in sorted(Base.registry.mappers, key=lambda m: m.class_.__name__)
        if table_name(mapper) not in UNTRACKED_TABLES
    }


def check_tracked_tables() -> None:
    """Raise when a tracked table cannot be fed: each needs one integer
    primary key, its entity id."""
    for name, mapper in tracked_mappers().items():
        keys = mapper.primary_key
        if len(keys) != 1 or keys[0].type.python_type is not int:
            raise RuntimeError(
                f"Table {name} needs a single integer primary key for the change feed"
            )


def _is_tracked(obj: Any) -> bool:
    return table_name(inspect(obj).mapper) not in UNTRACKED_TABLES


def _value(column: Any, value: Any) -> Any:
    if value is not None and column.info.get(JSON_TEXT):
        return json.loads(value)
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def row_payload(obj: Any) -> dict[str, Any]:
    """The row of a model instance, by column name, as the feed and the
    snapshot give it: JSON text columns parsed, datetimes in ISO 8601."""
    mapper = inspect(obj).mapper
    payload: dict[str, Any] = {}
    for attr in mapper.column_attrs:
        column = attr.columns[0]
        payload[column.name] = _value(column, getattr(obj, attr.key))
    return payload


def _entity_id(obj: Any) -> int:
    state = inspect(obj)
    if state.identity is not None:
        entity_id: int = state.identity[0]
        return entity_id
    # A new row gets its identity after the flush, but has its id already.
    new_id: int = state.mapper.primary_key_from_instance(obj)[0]
    return new_id


def _upsert(obj: Any, now: datetime) -> dict[str, Any]:
    return {
        "created_at": now,
        "entity": table_name(inspect(obj).mapper),
        "entity_id": _entity_id(obj),
        "operation": ChangeOperation.UPSERT.value,
        "payload": json.dumps(row_payload(obj)),
    }


def _delete(entity: str, entity_id: int, now: datetime) -> dict[str, Any]:
    return {
        "created_at": now,
        "entity": entity,
        "entity_id": entity_id,
        "operation": ChangeOperation.DELETE.value,
        "payload": None,
    }


def _insert(session: Session, rows: list[dict[str, Any]]) -> None:
    if rows:
        session.connection().execute(insert(cast(Table, Change.__table__)), rows)


def record_upsert(session: Session, obj: Any) -> None:
    """Record a Core write of obj's row, as it is now. Call it in the write's
    transaction, after refreshing obj."""
    _insert(session, [_upsert(obj, utc_now())])


def record_delete(session: Session, entity: str, entity_id: int) -> None:
    """Record a delete the ORM does not see, such as a cascade in the DB."""
    _insert(session, [_delete(entity, entity_id, utc_now())])


@event.listens_for(Session, "after_flush")
def _record_flush(session: Session, _: Any) -> None:
    # new, dirty and deleted still hold what this flush wrote, and the new
    # rows have their ids.
    now = utc_now()
    rows = [_upsert(obj, now) for obj in session.new if _is_tracked(obj)]
    rows += [
        _upsert(obj, now)
        for obj in session.dirty
        if _is_tracked(obj) and session.is_modified(obj, include_collections=False)
    ]
    rows += [
        _delete(table_name(inspect(obj).mapper), _entity_id(obj), now)
        for obj in session.deleted
        if _is_tracked(obj)
    ]
    _insert(session, rows)


@event.listens_for(Session, "do_orm_execute")
def _refuse_unrecorded_writes(state: ORMExecuteState) -> None:
    if not (state.is_insert or state.is_update or state.is_delete):
        return
    if state.execution_options.get("change_recorded"):
        return
    table = getattr(state.statement, "table", None)
    name = getattr(table, "name", None)
    if name is not None and name not in UNTRACKED_TABLES:
        raise RuntimeError(
            f"A Core write to {name} would skip the change feed. Record it with "
            "record_upsert() or record_delete() and pass CHANGE_RECORDED."
        )
