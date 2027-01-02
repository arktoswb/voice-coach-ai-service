import json
import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from fastapi import APIRouter, Request
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.core.config import (
    AppConfig,
    ConfigError,
    FromClient,
    TelemetryServerEvents,
    load_config,
)
from app.main import create_app
from app.services.telemetry.doc import render_catalog, splice
from app.services.telemetry.events import (
    ClientEvent,
    TelemetryError,
    TelemetryRecord,
)
from app.services.telemetry.store import TelemetryStore, emit

PARTS = {"state_before", "state_after", "event_data"}
SYSTEM = {"client": "website", "device_type": "phone", "browser": "safari"}


def _field(kind: str, required: bool = True, **more: Any) -> dict[str, Any]:
    return {"type": kind, "description": "", "required": required, **more}


# Server events for the tests. The real list starts empty: each event is added
# with the server code that emits it.
TEST_SERVER_EVENTS: list[dict[str, Any]] = [
    {"name": "user_logged_in", "requires_user": True, "fields": {}},
    {"name": "user_logged_out", "requires_user": True, "fields": {}},
    {
        "name": "artifact_created",
        "requires_user": True,
        "fields": {
            "artifact_id": _field("string"),
            "origin": _field("enum", values=["manual", "ai"]),
            "step_count": _field("integer"),
            "task_id": _field("string", required=False),
        },
        "level_by": {"field": "origin", "levels": {"ai": "success"}},
    },
    {
        "name": "artifact_deleted",
        "requires_user": True,
        "fields": {"artifact_id": _field("string")},
    },
    {
        "name": "feature_request_submitted",
        "requires_user": True,
        "fields": {"message": _field("string", max_length=10000)},
    },
]
TEST_SERVER_EVENTS = [
    {"description": "Test.", "level": "info", **e} for e in TEST_SERVER_EVENTS
]


@pytest.fixture
def config(config: AppConfig) -> AppConfig:
    """The test configs with the test server events."""
    base = config
    events = TelemetryServerEvents.model_validate(
        {"description": "Test server events.", "events": TEST_SERVER_EVENTS}
    )
    telemetry = base.telemetry.model_copy(update={"server_events": events})
    return base.model_copy(update={"telemetry": telemetry})


@pytest.fixture
def headers(config: AppConfig, current_version: str) -> dict[str, str]:
    check = config.api.version_check
    return {
        check.requested_api_version_header: current_version,
        check.client_version_header: "web 1.2.3",
    }


def _event(**changes: Any) -> dict[str, Any]:
    """A client event. Its name, screens and fields are the client's own."""
    event: dict[str, Any] = {
        "event_id": str(uuid4()),
        "event": "player_command",
        "client_system": SYSTEM,
        "time_user": "2026-12-07T10:15:02+01:00",
        "session_id": "s1",
        "user_id": "u1",
        "state_before": {"screen": "player", "player_state": "playing", "step": 3},
        "state_after": {"screen": "player", "player_state": "paused", "step": 3},
        "event_data": {"artifact_id": "a1", "command": "pause", "input": "voice"},
    }
    event.update(changes)
    return event


def _send(client: TestClient, headers: dict[str, str], *events: Any) -> Any:
    return client.post("/telemetry/events", headers=headers, json={"events": events})


# Client events: the service checks the format, not the names.


def test_valid_event_is_stored_with_server_fields(
    client: TestClient,
    headers: dict[str, str],
    telemetry_store: TelemetryStore,
    current_version: str,
) -> None:
    event = _event()
    response = _send(client, headers, event)
    assert response.status_code == 200
    assert response.json() == {"accepted": [event["event_id"]], "rejected": []}
    [record] = telemetry_store.read()
    assert str(record.event_id) == event["event_id"]
    assert record.emitter == "website"
    assert record.time_server is not None
    assert record.client_version == "web 1.2.3"
    assert record.api_version == current_version
    assert record.event_data == event["event_data"]


def test_client_event_keeps_its_level_or_gets_the_default(
    client: TestClient,
    headers: dict[str, str],
    config: AppConfig,
    telemetry_store: TelemetryStore,
) -> None:
    levels = config.telemetry.contract.levels
    sent = [_event(level=name) for name in levels.names]
    assert _send(client, headers, *sent, _event()).status_code == 200
    found = [record.level for record in telemetry_store.read()]
    assert found == [*levels.names, levels.default]
    response = _send(client, headers, _event(level="loud"))
    assert response.status_code == 422
    [rejected] = response.json()["rejected"]
    assert "level must be one of" in rejected["errors"][0]


def test_client_defines_its_own_events_and_screens(
    client: TestClient, headers: dict[str, str]
) -> None:
    event = _event(
        event="widget_pinned",
        state_before={"screen": "home_widget", "size": 2.5, "dark": True},
        state_after=None,
        event_data={"note": "x" * 10000},
    )
    assert _send(client, headers, event).status_code == 200


def test_event_without_state_or_data_is_valid(
    client: TestClient, headers: dict[str, str]
) -> None:
    event = _event(event="app_opened", user_id=None)
    for part in PARTS:
        del event[part]
    assert _send(client, headers, event).status_code == 200


@pytest.mark.parametrize(
    ("changes", "error"),
    [
        ({"event": "artifact_created"}, "is a server event"),
        ({"event": "Bad-Name"}, "event name 'Bad-Name' does not match"),
        ({"event": "player_command\n"}, "event name 'player_command\\n' does not"),
        ({"state_after": {"screen": "player\n"}}, "state_after.screen: the name"),
        ({"event_data": {"note\n": "x"}}, "the name does not match"),
        (
            {"state_before": {"player_state": "playing"}},
            "state_before.screen is required",
        ),
        ({"state_after": {"screen": 3}}, "state_after.screen is required"),
        ({"state_after": {"screen": "Player View"}}, "state_after.screen: the name"),
        (
            {"state_before": "player"},
            "state_before: Input should be a valid dictionary",
        ),
        (
            {"event_data": {"Artifact Id": "a1"}},
            "event_data.Artifact Id: the name does not match",
        ),
        (
            {"event_data": {"steps": [1, 2]}},
            "event_data.steps must be a string, number or boolean",
        ),
        ({"event_data": {"nested": {"a": 1}}}, "must be a string, number or boolean"),
        (
            {"event_data": {"note": None}},
            "event_data.note must be a string, number or boolean",
        ),
        ({"event_data": {"note": "x" * 10001}}, "event_data.note is longer than 10000"),
        (
            {"event_data": {f"f{i}": i for i in range(31)}},
            "event_data has more than 30 fields",
        ),
        ({"client_system": {"client": "server"}}, "client_system.client must be"),
        ({"client_system": {"device_type": "phone"}}, "client_system.client must be"),
        (
            {"client_system": {**SYSTEM, "gpu": "x"}},
            "client_system.gpu is not a field here",
        ),
        (
            {"client_system": {**SYSTEM, "device_type": "car"}},
            "client_system.device_type must be one of",
        ),
        ({"client_system": {**SYSTEM, "os": "iOS"}}, "client_system.os must be one of"),
        (
            {"client_system": {**SYSTEM, "browser": "Safari"}},
            "client_system.browser must be one of",
        ),
        ({"client_system": "website"}, "client_system"),
        ({"time_server": "2026-12-07T09:15:02Z"}, "time_server"),
        ({"time_user": "2026-12-07T10:15:02"}, "time_user"),
        ({"event_id": "not-a-uuid"}, "event_id"),
    ],
    ids=[
        "server-event-name",
        "bad-event-name",
        "event-name-newline",
        "screen-name-newline",
        "field-name-newline",
        "state-without-screen",
        "screen-not-string",
        "bad-screen-name",
        "state-not-object",
        "bad-field-name",
        "list-value",
        "object-value",
        "null-value",
        "string-too-long",
        "too-many-fields",
        "server-client",
        "no-client",
        "unknown-system-field",
        "bad-device-type",
        "free-text-os",
        "free-text-browser",
        "system-not-object",
        "server-field-sent",
        "naive-time",
        "bad-id",
    ],
)
def test_invalid_event_rejected(
    client: TestClient,
    headers: dict[str, str],
    telemetry_store: TelemetryStore,
    changes: dict[str, Any],
    error: str,
) -> None:
    response = _send(client, headers, _event(**changes))
    assert response.status_code == 422
    body = response.json()
    assert body["accepted"] == []
    [rejected] = body["rejected"]
    assert rejected["index"] == 0
    assert any(error in e for e in rejected["errors"]), rejected["errors"]
    assert telemetry_store.read() == []


def test_valid_events_kept_when_others_rejected(
    client: TestClient, headers: dict[str, str], telemetry_store: TelemetryStore
) -> None:
    good = _event()
    response = _send(client, headers, good, _event(event="artifact_created"))
    assert response.status_code == 422
    assert response.json()["accepted"] == [good["event_id"]]
    assert [str(r.event_id) for r in telemetry_store.read()] == [good["event_id"]]


@pytest.mark.parametrize("entry", [None, "text", 7, ["list"]])
def test_non_object_entry_rejects_only_itself(
    client: TestClient,
    headers: dict[str, str],
    telemetry_store: TelemetryStore,
    entry: Any,
) -> None:
    good = _event()
    response = _send(client, headers, good, entry)
    assert response.status_code == 422
    body = response.json()
    assert body["accepted"] == [good["event_id"]]
    assert body["rejected"][0]["index"] == 1
    assert body["rejected"][0]["event_id"] is None
    assert [str(r.event_id) for r in telemetry_store.read()] == [good["event_id"]]


def test_too_many_events(
    client: TestClient, headers: dict[str, str], config: AppConfig
) -> None:
    ingest = config.telemetry.contract.ingest
    events = [_event() for _ in range(ingest.max_events_per_request + 1)]
    response = _send(client, headers, *events)
    assert response.status_code == ingest.too_many_events.status
    assert response.json()["error"]["code"] == ingest.too_many_events.code


def test_ingest_needs_api_version(client: TestClient) -> None:
    response = client.post("/telemetry/events", json={"events": [_event()]})
    assert response.status_code == 400


def test_rejected_event_is_logged_as_error(
    client: TestClient, headers: dict[str, str], caplog: pytest.LogCaptureFixture
) -> None:
    bad = _event(event="artifact_created")
    with caplog.at_level(logging.ERROR, logger="app.routers.telemetry"):
        _send(client, headers, _event(), bad)
    [log] = caplog.records
    assert log.levelno == logging.ERROR
    message = log.getMessage()
    assert "artifact_created" in message
    assert bad["event_id"] in message
    assert "is a server event" in message
    assert "web 1.2.3" in message


def test_accepted_events_are_not_logged(
    client: TestClient, headers: dict[str, str], caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.ERROR, logger="app.routers.telemetry"):
        _send(client, headers, _event())
    assert caplog.records == []


@pytest.mark.parametrize("separator", [" ", " ", "\x85", "\r", "\n"])
def test_store_reads_text_with_line_separators(
    client: TestClient,
    headers: dict[str, str],
    telemetry_store: TelemetryStore,
    separator: str,
) -> None:
    heard = f"next{separator}step"
    event = _event(event_data={"heard_text": heard})
    assert _send(client, headers, event, _event()).status_code == 200
    records = telemetry_store.read()
    assert len(records) == 2
    assert records[0].event_data["heard_text"] == heard


# Server events: a closed list with typed event_data fields.


@pytest.fixture
def server_client(
    config: AppConfig, telemetry_store: TelemetryStore
) -> Iterator[TestClient]:
    """A started client, so the DB is migrated, with a route that emits."""
    app = create_app(config, telemetry_store)
    router = APIRouter()

    @router.post("/emit")
    def emit_event(body: dict[str, Any], request: Request) -> dict[str, str]:
        record = emit(
            request,
            body["event"],
            user_id=body.get("user_id", "u1"),
            state_before=body.get("state_before"),
            event_data=body.get("event_data"),
        )
        return {"event_id": str(record.event_id)}

    app.include_router(router)
    with TestClient(app, raise_server_exceptions=True) as client:
        yield client


def test_server_event_takes_envelope_from_headers(
    server_client: TestClient,
    headers: dict[str, str],
    config: AppConfig,
    telemetry_store: TelemetryStore,
) -> None:
    names = config.telemetry.contract.request_headers
    response = server_client.post(
        "/emit",
        json={"event": "user_logged_in"},
        headers={
            **headers,
            names.client_system: json.dumps(SYSTEM),
            names.session_id: "s9",
            names.time_user: "2026-12-07T10:00:00+02:00",
        },
    )
    assert response.status_code == 200
    [record] = telemetry_store.read()
    assert record.emitter == config.telemetry.contract.server_emitter
    assert record.client_system == SYSTEM
    assert record.session_id == "s9"
    assert record.time_user is not None
    assert record.time_user.utcoffset() is not None
    assert record.client_version == "web 1.2.3"


def test_server_event_without_headers_has_null_envelope(
    server_client: TestClient, headers: dict[str, str], telemetry_store: TelemetryStore
) -> None:
    server_client.post("/emit", json={"event": "user_logged_out"}, headers=headers)
    [record] = telemetry_store.read()
    assert (record.client_system, record.session_id, record.time_user) == (
        None,
        None,
        None,
    )


@pytest.mark.parametrize(
    "header",
    ["not json", "[1]", '{"client": "server"}', '{"client": "website", "gpu": 1}'],
)
def test_server_event_ignores_bad_client_system_header(
    server_client: TestClient,
    headers: dict[str, str],
    config: AppConfig,
    telemetry_store: TelemetryStore,
    header: str,
) -> None:
    names = config.telemetry.contract.request_headers
    response = server_client.post(
        "/emit",
        json={"event": "user_logged_out"},
        headers={**headers, names.client_system: header},
    )
    assert response.status_code == 200
    [record] = telemetry_store.read()
    assert record.client_system is None


def test_server_event_with_event_data_is_stored(
    server_client: TestClient, headers: dict[str, str], telemetry_store: TelemetryStore
) -> None:
    data = {"artifact_id": "a1", "origin": "ai", "step_count": 4, "task_id": "t1"}
    body = {"event": "artifact_created", "event_data": data}
    assert server_client.post("/emit", json=body, headers=headers).status_code == 200
    [record] = telemetry_store.read()
    assert record.event_data == data


def test_server_event_level_follows_the_catalog_and_the_outcome(
    server_client: TestClient, headers: dict[str, str], telemetry_store: TelemetryStore
) -> None:
    for origin in ("manual", "ai"):
        data = {"artifact_id": "a1", "origin": origin, "step_count": 4}
        body = {"event": "artifact_created", "event_data": data}
        server_client.post("/emit", json=body, headers=headers)
    assert [r.level for r in telemetry_store.read()] == ["info", "success"]


@pytest.mark.parametrize(
    ("body", "error"),
    [
        ({"event": "player_command"}, "unknown server event"),
        ({"event": "user_logged_in", "user_id": None}, "needs user_id"),
        (
            {"event": "user_logged_in", "state_before": {"screen": "login"}},
            "server events have no state",
        ),
        (
            {"event": "artifact_deleted", "event_data": {}},
            "event_data.artifact_id is required",
        ),
        (
            {"event": "artifact_deleted", "event_data": {"artifact_id": "a1", "x": 1}},
            "event_data.x is not a field here",
        ),
        (
            {
                "event": "artifact_created",
                "event_data": {"artifact_id": "a1", "origin": "x", "step_count": 1},
            },
            "event_data.origin must be one of",
        ),
        (
            {
                "event": "artifact_created",
                "event_data": {"artifact_id": "a1", "origin": "ai", "step_count": -1},
            },
            "0 or more",
        ),
        (
            {"event": "artifact_deleted", "event_data": {"artifact_id": "a" * 201}},
            "longer than 200",
        ),
    ],
    ids=[
        "unknown",
        "no-user",
        "with-state",
        "missing-field",
        "unknown-field",
        "bad-enum",
        "negative",
        "too-long",
    ],
)
def test_invalid_server_event_raises(
    server_client: TestClient,
    headers: dict[str, str],
    body: dict[str, Any],
    error: str,
) -> None:
    with pytest.raises(TelemetryError, match=error):
        server_client.post("/emit", json=body, headers=headers)


def test_server_text_field_has_its_own_limit(
    server_client: TestClient, headers: dict[str, str], config: AppConfig
) -> None:
    [event] = [
        e
        for e in config.telemetry.server_events.events
        if e.name == "feature_request_submitted"
    ]
    limit = event.fields["message"].max_length
    assert limit is not None and limit > config.telemetry.contract.max_string_length
    ok = {"event": "feature_request_submitted", "event_data": {"message": "x" * limit}}
    assert server_client.post("/emit", json=ok, headers=headers).status_code == 200
    too_long = {
        "event": "feature_request_submitted",
        "event_data": {"message": "x" * (limit + 1)},
    }
    with pytest.raises(TelemetryError, match="longer than"):
        server_client.post("/emit", json=too_long, headers=headers)


# The config and its doc.


def test_doc_matches_config() -> None:
    telemetry = load_config(env_file=None).telemetry
    doc = telemetry.contract.doc_path.read_text(encoding="utf-8")
    assert doc == splice(doc, render_catalog(telemetry)), (
        "integration_docs/TELEMETRY.md is out of date. Run: uv run telemetry-doc"
    )


def test_envelope_config_matches_models(config: AppConfig) -> None:
    envelope = {f.name: f for f in config.telemetry.contract.envelope}
    assert set(envelope) == set(TelemetryRecord.model_fields) - PARTS
    client_fields = ClientEvent.model_fields
    for name, field in envelope.items():
        if field.from_client is FromClient.NEVER:
            assert name not in client_fields, name
            continue
        required = field.from_client is FromClient.REQUIRED
        assert client_fields[name].is_required() == required, name
        # A field a client must send may not be null; an optional one may.
        with_null = {**_event(), name: None}
        if required:
            with pytest.raises(ValidationError):
                ClientEvent.model_validate(with_null)
        else:
            ClientEvent.model_validate(with_null)


def _edit_telemetry(configs: Path, name: str, change: Any) -> None:
    path = configs / "telemetry" / name
    data = json.loads(path.read_text())
    change(data)
    path.write_text(json.dumps(data))


_reserved = {"type": "string", "description": ""}
SERVER = "server_events.json"
_valid = TEST_SERVER_EVENTS[2]


def _add(**changes: Any) -> Any:
    return lambda d: d["events"].append({**_valid, **changes})


def test_server_event_in_config_loads(configs_copy: Path) -> None:
    _edit_telemetry(configs_copy, SERVER, _add(name="example_event"))
    config = load_config(configs_copy, env_file=None)
    assert config.telemetry.find_server_event("example_event") is not None


@pytest.mark.parametrize(
    ("name", "change"),
    [
        (SERVER, lambda d: d["events"].extend([_valid, _valid])),
        (SERVER, _add(name="Bad-Name")),
        (SERVER, _add(name="artifact_created\n")),
        (SERVER, _add(fields={"Bad Field": _field("string")})),
        (SERVER, _add(fields={"note": _reserved})),
        (SERVER, _add(state_before=None)),
        (SERVER, _add(name="example_event", level="loud")),
        (
            SERVER,
            _add(
                name="example_event",
                level_by={"field": "origin", "levels": {"ai": "loud"}},
            ),
        ),
        (
            SERVER,
            _add(
                name="example_event",
                level_by={"field": "origin", "levels": {"robot": "info"}},
            ),
        ),
        ("contract.json", lambda d: d["levels"].update(default="loud")),
        (SERVER, _add(fields={"x": _field("enum")})),
        (SERVER, _add(fields={"x": _field("integer", max_length=5)})),
        ("contract.json", lambda d: d["emitters"][1].update(is_client=False)),
        ("contract.json", lambda d: d["emitters"][0].update(is_client=True)),
        ("contract.json", lambda d: d["client_events"].update(max_fields=0)),
        ("client_system.json", lambda d: d["fields"].update(client=_reserved)),
    ],
    ids=[
        "duplicate-event",
        "bad-event-name",
        "event-name-newline",
        "bad-field-name",
        "field-without-required",
        "state-on-server-event",
        "unknown-level",
        "unknown-level-by-value",
        "level-by-unknown-value",
        "unknown-default-level",
        "enum-without-values",
        "max-length-on-integer",
        "two-servers",
        "no-server",
        "no-client-fields",
        "client-reserved",
    ],
)
def test_telemetry_config_rules_enforced(
    configs_copy: Path, name: str, change: Any
) -> None:
    _edit_telemetry(configs_copy, name, change)
    with pytest.raises(ConfigError, match="configs/telemetry/"):
        load_config(configs_copy, env_file=None)


def test_stray_file_in_telemetry_folder_fails(configs_copy: Path) -> None:
    (configs_copy / "telemetry" / "stray.json").write_text("{}")
    with pytest.raises(ConfigError, match="configs/telemetry/"):
        load_config(configs_copy, env_file=None)
