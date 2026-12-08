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
    ANY_SCREEN,
    TelemetryConfig,
    TelemetryField,
    TelemetryFields,
    TelemetryFieldType,
    TelemetryState,
)

# The key of a state that names its screen.
SCREEN = "screen"
# The optional key of a state that holds the client's own name for its view.
CLIENT_SCREEN = "client_screen"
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
    client_system: dict[str, Any]
    time_user: AwareDatetime
    session_id: str = Field(min_length=1)
    user_id: str | None = None
    state_before: Part = None
    state_after: Part = None
    data: dict[str, Any] = Field(default_factory=dict)


class TelemetryRecord(BaseModel):
    """One event as stored: the whole envelope plus the event's parts."""

    model_config = ConfigDict(extra="forbid")

    event_id: UUID
    event: str
    emitter: str
    time_server: datetime
    time_user: AwareDatetime | None
    user_id: str | None
    session_id: str | None
    client_system: dict[str, Any] | None
    client_version: str | None
    api_version: str
    state_before: Part
    state_after: Part
    data: dict[str, Any]


def _check_value(
    telemetry: TelemetryConfig, field: TelemetryField, name: str, value: Any, label: str
) -> str | None:
    where = f"{label}.{name}"
    match field.type:
        case TelemetryFieldType.STRING:
            if not isinstance(value, str):
                return f"{where} must be a string"
            limit = field.max_length or telemetry.max_string_length
            if len(value) > limit:
                return f"{where} is longer than {limit}"
        case TelemetryFieldType.INTEGER:
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                return f"{where} must be an integer, 0 or more"
        case TelemetryFieldType.BOOLEAN:
            if not isinstance(value, bool):
                return f"{where} must be true or false"
        case TelemetryFieldType.ENUM:
            if value not in (field.values or []):
                return f"{where} must be one of {field.values}"
    return None


def _check_part(
    telemetry: TelemetryConfig,
    label: str,
    spec: TelemetryFields | None,
    value: Part,
) -> list[str]:
    if spec is None:
        return [] if not value else [f"{label} is not allowed for this event"]
    value = value or {}
    if not isinstance(value, dict):
        return [f"{label} must be an object"]
    screens = spec.screens if isinstance(spec, TelemetryState) else None
    allowed = set(spec.names) | ({SCREEN, CLIENT_SCREEN} if screens else set())
    required = set(spec.required) | ({SCREEN} if screens else set())
    errors = [
        f"{label}.{k} is not a field of this event" for k in value if k not in allowed
    ]
    errors += [f"{label}.{k} is required" for k in sorted(required - set(value))]
    for key, item in value.items():
        if key == SCREEN and screens:
            choices = list(telemetry.screens) if screens == ANY_SCREEN else screens
            if item not in choices:
                errors.append(f"{label}.{SCREEN} must be one of {choices}")
        elif key == CLIENT_SCREEN and screens:
            limit = telemetry.max_string_length
            if not isinstance(item, str) or len(item) > limit:
                errors.append(
                    f"{label}.{CLIENT_SCREEN} must be a string of at most {limit}"
                )
        elif key in allowed and (
            error := _check_value(telemetry, telemetry.fields[key], key, item, label)
        ):
            errors.append(error)
    return errors


def check_client_system(telemetry: TelemetryConfig, value: Any) -> list[str]:
    """Why a client_system does not match the config. Empty when it does."""
    label = "client_system"
    if not isinstance(value, dict):
        return [f"{label} must be an object"]
    kinds = telemetry.client_emitters
    errors = []
    if value.get(CLIENT) not in kinds:
        errors.append(f"{label}.{CLIENT} must be one of {kinds}")
    fields = telemetry.client_system_fields
    for key, item in value.items():
        if key == CLIENT:
            continue
        if key not in fields:
            errors.append(f"{label}.{key} is not a client system field")
        elif error := _check_value(telemetry, fields[key], key, item, label):
            errors.append(error)
    return errors


def check_event(
    telemetry: TelemetryConfig,
    *,
    event: str,
    emitter: str,
    user_id: str | None,
    state_before: Part,
    state_after: Part,
    data: Part,
) -> list[str]:
    """Why the event does not match the config. Empty when it does."""
    spec = telemetry.find(event)
    if spec is None:
        return [f"unknown event {event!r}"]
    errors = []
    if emitter not in spec.emitted_by:
        errors.append(f"{event} is emitted by {spec.emitted_by}, not {emitter}")
    if spec.requires_user and user_id is None:
        errors.append(f"{event} needs user_id")
    values = {"state_before": state_before, "state_after": state_after, "data": data}
    for label, part in spec.parts.items():
        errors += _check_part(telemetry, label, part, values[label])
    return errors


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
        data=event.data,
    )
    if errors:
        return None, errors
    record = TelemetryRecord(
        **event.model_dump(),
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
    data: Part = None,
) -> TelemetryRecord:
    """A server event for the request that caused it. Raises TelemetryError when
    the event does not match the config: that is a bug in the service."""
    emitter = telemetry.server_emitter
    errors = check_event(
        telemetry,
        event=event,
        emitter=emitter,
        user_id=user_id,
        state_before=state_before,
        state_after=state_after,
        data=data,
    )
    if errors:
        raise TelemetryError("; ".join(errors))
    headers = telemetry.request_headers
    return TelemetryRecord(
        event_id=uuid4(),
        event=event,
        emitter=emitter,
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
        data=data or {},
    )
