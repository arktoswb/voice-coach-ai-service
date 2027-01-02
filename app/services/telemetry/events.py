"""Telemetry events: the wire format, the stored record, and the check against
the closed list of events in the telemetry config.

Events from clients arrive as ClientEvent. The service adds what only it knows
(emitter, server time, versions from the request headers) and stores a
TelemetryRecord. Server events are built the same way from the request that
caused them. Both go through check_event, so an event that the config does not
list, or a field it does not allow, never gets stored. Either way it is logged
as an error: the ingest router logs rejected client events, and an invalid
server event raises TelemetryError, which fails the request and logs a
traceback.
"""

import math
import re
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
)
from starlette.requests import Request

from app.core.config import (
    TelemetryConfig,
    TelemetryField,
    TelemetryFieldType,
    TelemetryServerEvent,
)

# The key of a client event's state that names its screen.
SCREEN = "screen"
# The key of client_system that names the client emitter.
CLIENT = "client"

Part = dict[str, Any] | None
_JSON_OBJECT = TypeAdapter(dict[str, Any])


class TelemetryError(Exception):
    """The service tried to emit an event that does not match the config."""


class ClientEvent(BaseModel):
    """One event as a client sends it. Envelope fields with from_client never
    are absent: the service sets them."""

    model_config = ConfigDict(extra="forbid")

    event_id: UUID
    event: str
    # None: the default level.
    level: str | None = None
    client_system: dict[str, Any]
    time_user: AwareDatetime
    session_id: str = Field(min_length=1)
    user_id: str | None = None
    state_before: Part = None
    state_after: Part = None
    event_data: dict[str, Any] = Field(default_factory=dict)


class TelemetryRecord(BaseModel):
    """One event as stored: the whole envelope plus the event's parts."""

    model_config = ConfigDict(extra="forbid")

    event_id: UUID
    event: str
    emitter: str
    level: str
    time_server: datetime
    time_user: AwareDatetime | None
    user_id: str | None
    session_id: str | None
    client_system: dict[str, Any] | None
    client_version: str | None
    api_version: str
    state_before: Part
    state_after: Part
    event_data: dict[str, Any]


def _check_value(
    telemetry: TelemetryConfig, field: TelemetryField, name: str, value: Any, label: str
) -> str | None:
    where = f"{label}.{name}"
    match field.type:
        case TelemetryFieldType.STRING:
            if not isinstance(value, str):
                return f"{where} must be a string"
            limit = field.max_length or telemetry.contract.max_string_length
            if len(value) > limit:
                return f"{where} is longer than {limit}"
        case TelemetryFieldType.INTEGER:
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                return f"{where} must be an integer, 0 or more"
        case TelemetryFieldType.BOOLEAN:
            if not isinstance(value, bool):
                return f"{where} must be true or false"
        case TelemetryFieldType.OBJECT:
            if not isinstance(value, dict):
                return f"{where} must be an object"
        case TelemetryFieldType.ENUM:
            if value not in (field.values or []):
                return f"{where} must be one of {field.values}"
    return None


def _check_fields(
    telemetry: TelemetryConfig,
    label: str,
    fields: dict[str, TelemetryField],
    value: dict[str, Any],
    skip: tuple[str, ...] = (),
) -> list[str]:
    """Type errors and unknown keys of value, against the given fields."""
    errors = []
    for key, item in value.items():
        if key in skip:
            continue
        if key not in fields:
            errors.append(f"{label}.{key} is not a field here")
        elif error := _check_value(telemetry, fields[key], key, item, label):
            errors.append(error)
    return errors


def _check_client_part(
    telemetry: TelemetryConfig, label: str, value: Part, *, state: bool
) -> list[str]:
    """Format errors of a client event's state or event_data. The service does not
    know the client's fields, only what any field may look like."""
    if value is None:
        return []
    if not isinstance(value, dict):
        return [f"{label} must be an object"]
    rules = telemetry.contract.client_events
    pattern = re.compile(telemetry.contract.name_pattern)
    errors = []
    if state and not isinstance(value.get(SCREEN), str):
        errors.append(f"{label}.{SCREEN} is required")
    if len(value) > rules.max_fields:
        errors.append(f"{label} has more than {rules.max_fields} fields")
    for key, item in value.items():
        where = f"{label}.{key}"
        if not pattern.fullmatch(key):
            errors.append(f"{where}: the name does not match {pattern.pattern}")
        elif isinstance(item, str):
            if len(item) > rules.max_string_length:
                errors.append(f"{where} is longer than {rules.max_string_length}")
            elif key == SCREEN and state and not pattern.fullmatch(item):
                errors.append(f"{where}: the name does not match {pattern.pattern}")
        elif isinstance(item, float) and not math.isfinite(item):
            errors.append(f"{where} must be a finite number")
        elif not isinstance(item, bool | int | float):
            errors.append(f"{where} must be a string, number or boolean")
    return errors


def _check_server_event_data(
    telemetry: TelemetryConfig, spec: TelemetryServerEvent, value: Part
) -> list[str]:
    label = "event_data"
    value = value or {}
    fields: dict[str, TelemetryField] = dict(spec.fields)
    required = [k for k, f in spec.fields.items() if f.required]
    errors = [f"{label}.{k} is required" for k in required if k not in value]
    return errors + _check_fields(telemetry, label, fields, value)


def check_event(
    telemetry: TelemetryConfig,
    *,
    event: str,
    emitter: str,
    user_id: str | None,
    state_before: Part,
    state_after: Part,
    event_data: Part,
) -> list[str]:
    """Why the event does not match the config. Empty when it does.

    A server event must be one of the server events, with their event_data fields.
    A client event must follow the format; its names belong to the client."""
    spec = telemetry.find_server_event(event)
    if emitter == telemetry.contract.server_emitter:
        if spec is None:
            return [f"unknown server event {event!r}"]
        errors = []
        if spec.requires_user and user_id is None:
            errors.append(f"{event} needs user_id")
        if state_before or state_after:
            errors.append("server events have no state")
        return errors + _check_server_event_data(telemetry, spec, event_data)
    if spec is not None:
        return [f"{event} is a server event; clients may not emit it"]
    pattern = re.compile(telemetry.contract.name_pattern)
    errors = []
    if not pattern.fullmatch(event):
        errors.append(f"event name {event!r} does not match {pattern.pattern}")
    errors += _check_client_part(telemetry, "state_before", state_before, state=True)
    errors += _check_client_part(telemetry, "state_after", state_after, state=True)
    return errors + _check_client_part(telemetry, "event_data", event_data, state=False)


def check_client_system(telemetry: TelemetryConfig, value: Any) -> list[str]:
    """Why a client_system does not match the config. Empty when it does."""
    label = "client_system"
    if not isinstance(value, dict):
        return [f"{label} must be an object"]
    kinds = telemetry.contract.client_emitters
    errors = []
    if value.get(CLIENT) not in kinds:
        errors.append(f"{label}.{CLIENT} must be one of {kinds}")
    fields = telemetry.client_system.fields
    return errors + _check_fields(telemetry, label, fields, value, (CLIENT,))


def record_from_client(
    telemetry: TelemetryConfig, event: ClientEvent, request: Request
) -> tuple[TelemetryRecord | None, list[str]]:
    """The record to store for a client event, or why it is rejected."""
    if errors := check_client_system(telemetry, event.client_system):
        return None, errors
    emitter: str = event.client_system[CLIENT]
    errors = check_event(
        telemetry,
        event=event.event,
        emitter=emitter,
        user_id=event.user_id,
        state_before=event.state_before,
        state_after=event.state_after,
        event_data=event.event_data,
    )
    levels = telemetry.contract.levels
    level = event.level if event.level is not None else levels.default
    if level not in levels.names:
        errors.append(f"level must be one of {levels.names}")
    if errors:
        return None, errors
    record = TelemetryRecord(
        **event.model_dump(exclude={"level"}),
        level=level,
        emitter=emitter,
        time_server=datetime.now(UTC),
        client_version=request.state.client_version,
        api_version=request.state.api_version,
    )
    return record, []


def _header_time(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _header_client_system(
    telemetry: TelemetryConfig, text: str | None
) -> dict[str, Any] | None:
    if not text:
        return None
    try:
        value = _JSON_OBJECT.validate_json(text)
    except ValidationError:
        return None
    return value if not check_client_system(telemetry, value) else None


def record_from_server(
    telemetry: TelemetryConfig,
    request: Request,
    event: str,
    *,
    user_id: str | None,
    state_before: Part = None,
    state_after: Part = None,
    event_data: Part = None,
) -> TelemetryRecord:
    """A server event for the request that caused it. Raises TelemetryError when
    the event does not match the config: that is a bug in the service."""
    emitter = telemetry.contract.server_emitter
    errors = check_event(
        telemetry,
        event=event,
        emitter=emitter,
        user_id=user_id,
        state_before=state_before,
        state_after=state_after,
        event_data=event_data,
    )
    spec = telemetry.find_server_event(event)
    if errors or spec is None:
        raise TelemetryError("; ".join(errors))
    headers = telemetry.contract.request_headers
    return TelemetryRecord(
        event_id=uuid4(),
        event=event,
        emitter=emitter,
        level=spec.level_of(event_data or {}),
        time_server=datetime.now(UTC),
        time_user=_header_time(request.headers.get(headers.time_user)),
        user_id=user_id,
        session_id=request.headers.get(headers.session_id) or None,
        client_system=_header_client_system(
            telemetry, request.headers.get(headers.client_system)
        ),
        client_version=request.state.client_version,
        api_version=request.state.api_version,
        state_before=state_before or None,
        state_after=state_after or None,
        event_data=event_data or {},
    )
