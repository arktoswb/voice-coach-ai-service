"""Writes changes of analytics entities, by the change feed config.

A service that writes a row of an entity the config lists calls
record_upsert() or record_delete() in the same transaction, before it
commits. For an update it passes the row's payload from before the write,
from analytics_payload(), and record_upsert() records only when the
configured fields changed. A row of a table the config does not list records
nothing, so the config alone decides what analytics gets. Telemetry events
are recorded with record_telemetry(), and kept nowhere else. The payload holds
the entity's fields from the config: JSON text columns parsed, datetimes in
ISO 8601.
"""

import json
from datetime import datetime
from typing import Any, cast

from sqlalchemy import Table, inspect
from sqlalchemy.orm import Mapper, Session

from app.core.config import AppConfig, ConfigError
from app.core.database import Base, utc_now
from app.models import AnalyticsChange, AnalyticsChangeOperation
from app.models.analytics_change import JSON_TEXT


def _table(mapper: Mapper[Any]) -> str:
    return cast(Table, mapper.local_table).name


def mapper_of(table: str) -> Mapper[Any] | None:
    return next((m for m in Base.registry.mappers if _table(m) == table), None)


def check_entities(config: AppConfig) -> None:
    """Raise ConfigError when an entity of the config does not fit its table:
    the table must exist with one integer primary key, the entity id, and
    every field must be one of its other columns."""
    for name, entity in config.analytics_change_feed.entities.items():
        where = f"Analytics change feed config, entity {name}"
        mapper = mapper_of(entity.table)
        if mapper is None:
            raise ConfigError(f"{where}: no table {entity.table}")
        keys = mapper.primary_key
        if len(keys) != 1 or keys[0].type.python_type is not int:
            raise ConfigError(f"{where}: needs a single integer primary key")
        columns = {c.name for c in mapper.columns} - {keys[0].name}
        unknown = set(entity.fields) - columns
        if unknown:
            raise ConfigError(f"{where}: no columns {sorted(unknown)}")


def _value(column: Any, value: Any) -> Any:
    if value is not None and column.info.get(JSON_TEXT):
        return json.loads(value)
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def row_id(obj: Any) -> int:
    mapper = inspect(obj).mapper
    value: int = getattr(obj, mapper.get_property_by_column(mapper.primary_key[0]).key)
    return value


def payload(config: AppConfig, entity: str, obj: Any) -> dict[str, Any]:
    """The entity's fields of obj, as changes and the snapshot give them."""
    mapper = inspect(obj).mapper
    result: dict[str, Any] = {}
    for field in config.analytics_change_feed.entities[entity].fields:
        column = mapper.columns[field]
        key = mapper.get_property_by_column(column).key
        result[field] = _value(column, getattr(obj, key))
    return result


def _entity(config: AppConfig, obj: Any) -> str | None:
    return config.analytics_change_feed.entity_of_table(_table(inspect(obj).mapper))


def analytics_payload(config: AppConfig, obj: Any) -> dict[str, Any] | None:
    """obj's payload as it is now, to pass to record_upsert() as before.
    None when its table is not an analytics entity."""
    entity = _entity(config, obj)
    return None if entity is None else payload(config, entity, obj)


def record_upsert(
    db: Session, config: AppConfig, obj: Any, before: dict[str, Any] | None = None
) -> None:
    """Record obj's row as it is in the DB now, unless its payload equals
    before, the payload of an updated row from before the write. A new row is
    always recorded. Flushes first, so a new row has its id."""
    entity = _entity(config, obj)
    if entity is None:
        return
    db.flush()
    # The flush wrote the row, so this connection holds SQLite's write lock:
    # the refresh reads the latest committed row with this write on it, and
    # no other write can commit before ours. obj alone can be stale: a
    # request that changed one column still holds the others as it loaded
    # them, while another request may have changed them since.
    db.refresh(obj)
    after = payload(config, entity, obj)
    if after == before:
        return
    db.add(
        AnalyticsChange(
            created_at=utc_now(),
            entity=entity,
            entity_id=str(row_id(obj)),
            operation=AnalyticsChangeOperation.UPSERT.value,
            payload=json.dumps(after),
        )
    )


def record_delete(db: Session, config: AppConfig, obj: Any) -> None:
    """Record that obj's row is deleted. Analytics takes it out of its current
    snapshot; past snapshots keep it."""
    entity = _entity(config, obj)
    if entity is None:
        return
    db.add(
        AnalyticsChange(
            created_at=utc_now(),
            entity=entity,
            entity_id=str(row_id(obj)),
            operation=AnalyticsChangeOperation.DELETE.value,
            payload=None,
        )
    )


def record_telemetry(
    db: Session, config: AppConfig, event_id: str, record: dict[str, Any]
) -> None:
    """Record one telemetry event under the telemetry entity, with the
    event_id as entity id and the stored record as payload."""
    db.add(
        AnalyticsChange(
            created_at=utc_now(),
            entity=config.analytics_change_feed.telemetry.entity,
            entity_id=event_id,
            operation=AnalyticsChangeOperation.TELEMETRY_EVENT.value,
            payload=json.dumps(record),
        )
    )
