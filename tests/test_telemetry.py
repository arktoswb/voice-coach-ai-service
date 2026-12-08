import json
import logging
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from fastapi import APIRouter, Request
from fastapi.testclient import TestClient

from app.core.config import AppConfig, ConfigError, FromClient, load_config
from app.main import create_app
from app.services.telemetry.doc import render_catalog, splice
from app.services.telemetry.events import (
    ClientEvent,
    TelemetryError,
    TelemetryRecord,
)
from app.services.telemetry.store import TelemetryStore, emit

PARTS = {"state_before", "state_after", "data"}
SYSTEM = {"client": "website", "device_type": "phone", "browser": "safari"}


@pytest.fixture
def headers(config: AppConfig, current_version: str) -> dict[str, str]:
    check = config.api.version_check
    return {
        check.requested_api_version_header: current_version,
        check.client_version_header: "web 1.2.3",
    }


def _event(**changes: Any) -> dict[str, Any]:
    event: dict[str, Any] = {
        "event_id": str(uuid4()),
        "event": "player_command",
        "client_system": SYSTEM,
        "time_user": "2026-12-07T10:15:02+01:00",
        "session_id": "s1",
        "user_id": "u1",
        "state_before": {
            "screen": "player",
            "player_state": "playing",
            "step_index": 3,
        },
        "state_after": {"player_state": "paused", "step_index": 3},
        "data": {"artifact_id": "a1", "command": "pause", "input": "voice"},
    }
    event.update(changes)
    return event


def _send(client: TestClient, headers: dict[str, str], *events: dict[str, Any]) -> Any:
    return client.post("/telemetry/events", headers=headers, json={"events": events})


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
    assert record.data == event["data"]


@pytest.mark.parametrize(
    ("changes", "error"),
    [
        ({"event": "button_clicked"}, "unknown event"),
        (
            {
                "event": "user_registered",
                "state_before": None,
                "state_after": None,
                "data": {},
            },
            "emitted by",
        ),
        ({"client_system": {"client": "server"}}, "client_system.client must be"),
        ({"client_system": {"device_type": "phone"}}, "client_system.client must be"),
        ({"client_system": {**SYSTEM, "gpu": "x"}}, "not a client system field"),
        (
            {"client_system": {**SYSTEM, "device_type": "car"}},
            "client_system.device_type must be one of",
        ),
        ({"client_system": "website"}, "client_system"),
        ({"user_id": None}, "needs user_id"),
        ({"data": {"artifact_id": "a1", "command": "pause"}}, "data.input is required"),
        (
            {
                "data": {
                    "artifact_id": "a1",
                    "command": "pause",
                    "input": "voice",
                    "text": "hi",
                }
            },
            "data.text is not a field",
        ),
        (
            {"data": {"artifact_id": "a1", "command": "fly", "input": "voice"}},
            "data.command must be one of",
        ),
        (
            {"data": {"artifact_id": 7, "command": "pause", "input": "voice"}},
            "data.artifact_id must be a string",
        ),
        (
            {"data": {"artifact_id": "a" * 201, "command": "pause", "input": "voice"}},
            "longer than",
        ),
        (
            {
                "state_before": {
                    "screen": "player",
                    "player_state": "playing",
                    "step_index": -1,
                }
            },
            "0 or more",
        ),
        (
            {
                "state_before": {
                    "screen": "player",
                    "player_state": "playing",
                    "step_index": True,
                }
            },
            "must be an integer",
        ),
        (
            {
                "state_before": {
                    "screen": "settings",
                    "player_state": "playing",
                    "step_index": 0,
                }
            },
            "state_before.screen must be one of",
        ),
        (
            {"state_before": {"player_state": "playing", "step_index": 0}},
            "state_before.screen is required",
        ),
        ({"time_server": "2026-12-07T09:15:02Z"}, "time_server"),
        ({"time_user": "2026-12-07T10:15:02"}, "time_user"),
        ({"event_id": "not-a-uuid"}, "event_id"),
    ],
    ids=[
        "unknown-event",
        "server-only-event",
        "server-kind",
        "no-client",
        "unknown-system-field",
        "bad-device-type",
        "system-not-object",
        "no-user",
        "missing-field",
        "unknown-field",
        "bad-enum",
        "bad-type",
        "too-long",
        "negative",
        "bool-as-int",
        "wrong-screen",
        "no-screen",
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


def test_state_not_allowed_on_event_without_state(
    client: TestClient, headers: dict[str, str]
) -> None:
    event = _event(
        event="app_opened",
        user_id=None,
        state_before={"screen": "login"},
        state_after={"screen": "login"},
        data={"restored": False},
    )
    response = _send(client, headers, event)
    assert response.status_code == 422
    assert "state_before is not allowed" in response.json()["rejected"][0]["errors"][0]


def test_valid_events_kept_when_others_rejected(
    client: TestClient, headers: dict[str, str], telemetry_store: TelemetryStore
) -> None:
    good = _event()
    response = _send(client, headers, good, _event(event="nope"))
    assert response.status_code == 422
    assert response.json()["accepted"] == [good["event_id"]]
    assert [str(r.event_id) for r in telemetry_store.read()] == [good["event_id"]]


def test_too_many_events(
    client: TestClient, headers: dict[str, str], config: AppConfig
) -> None:
    ingest = config.telemetry.ingest
    events = [_event() for _ in range(ingest.max_events_per_request + 1)]
    response = _send(client, headers, *events)
    assert response.status_code == ingest.too_many_events.status
    assert response.json()["error"]["code"] == ingest.too_many_events.code


def test_ingest_needs_api_version(client: TestClient) -> None:
    response = client.post("/telemetry/events", json={"events": [_event()]})
    assert response.status_code == 400


@pytest.fixture
def server_client(config: AppConfig, telemetry_store: TelemetryStore) -> TestClient:
    app = create_app(config, telemetry_store)
    router = APIRouter()

    @router.post("/emit/{event}")
    def emit_event(event: str, request: Request) -> dict[str, str]:
        record = emit(request, event, user_id="u1")
        return {"event_id": str(record.event_id)}

    app.include_router(router)
    return TestClient(app, raise_server_exceptions=True)


def test_server_event_takes_envelope_from_headers(
    server_client: TestClient,
    headers: dict[str, str],
    config: AppConfig,
    telemetry_store: TelemetryStore,
) -> None:
    names = config.telemetry.request_headers
    response = server_client.post(
        "/emit/user_logged_in",
        headers={
            **headers,
            names.client_system: json.dumps(SYSTEM),
            names.session_id: "s9",
            names.time_user: "2026-12-07T10:00:00+02:00",
        },
    )
    assert response.status_code == 200
    [record] = telemetry_store.read()
    assert record.emitter == config.telemetry.server_emitter
    assert record.client_system == SYSTEM
    assert record.session_id == "s9"
    assert record.time_user is not None
    assert record.time_user.utcoffset() is not None
    assert record.client_version == "web 1.2.3"


def test_server_event_without_headers_has_null_envelope(
    server_client: TestClient, headers: dict[str, str], telemetry_store: TelemetryStore
) -> None:
    server_client.post("/emit/user_logged_out", headers=headers)
    [record] = telemetry_store.read()
    assert (record.client_system, record.session_id, record.time_user) == (
        None,
        None,
        None,
    )


@pytest.mark.parametrize("event", ["not_an_event", "player_command"])
def test_invalid_server_event_raises(
    server_client: TestClient, headers: dict[str, str], event: str
) -> None:
    with pytest.raises(TelemetryError):
        server_client.post(f"/emit/{event}", headers=headers)


def test_doc_matches_config(config: AppConfig) -> None:
    telemetry = config.telemetry
    doc = telemetry.doc_path.read_text(encoding="utf-8")
    assert doc == splice(doc, render_catalog(telemetry)), (
        "integration_docs/TELEMETRY.md is out of date. Run: uv run telemetry-doc"
    )


def test_envelope_config_matches_models(config: AppConfig) -> None:
    envelope = {f.name: f for f in config.telemetry.envelope}
    assert set(envelope) == set(TelemetryRecord.model_fields) - PARTS
    client_fields = ClientEvent.model_fields
    for name, field in envelope.items():
        if field.from_client is FromClient.NEVER:
            assert name not in client_fields, name
        else:
            required = field.from_client is FromClient.REQUIRED
            assert client_fields[name].is_required() == required, name


def _edit_telemetry(configs: Path, change: Any) -> None:
    path = configs / "system" / "telemetry.json"
    data = json.loads(path.read_text())
    change(data)
    path.write_text(json.dumps(data))


def _first_event(data: dict[str, Any]) -> dict[str, Any]:
    event: dict[str, Any] = data["events"][0]
    return event


@pytest.mark.parametrize(
    "change",
    [
        lambda d: d["events"].append(d["events"][0]),
        lambda d: _first_event(d).update(name="Bad-Name"),
        lambda d: _first_event(d).update(emitted_by=["fridge"]),
        lambda d: _first_event(d)["data"]["required"].append("no_such_field"),
        lambda d: _first_event(d)["state_after"].update(screens=["no_such_screen"]),
        lambda d: _first_event(d)["data"].update(optional=["restored"]),
        lambda d: d["emitters"][1].update(is_client=False),
        lambda d: d["emitters"][0].update(is_client=True),
        lambda d: d["fields"].update(screen={"type": "string", "description": ""}),
        lambda d: d["fields"].update(x={"type": "enum", "description": ""}),
        lambda d: d["fields"]["step_count"].update(max_length=5),
    ],
    ids=[
        "duplicate-event",
        "bad-name",
        "unknown-emitter",
        "unknown-field",
        "unknown-screen",
        "field-twice",
        "two-servers",
        "no-server",
        "screen-reserved",
        "enum-without-values",
        "max-length-on-integer",
    ],
)
def test_telemetry_config_rules_enforced(configs_copy: Path, change: Any) -> None:
    _edit_telemetry(configs_copy, change)
    with pytest.raises(ConfigError, match="telemetry.json"):
        load_config(configs_copy, env_file=None)


def test_text_field_has_its_own_limit(
    client: TestClient, headers: dict[str, str], config: AppConfig
) -> None:
    limit = config.telemetry.fields["heard_text"].max_length
    assert limit is not None and limit > config.telemetry.max_string_length
    data = {"artifact_id": "a1", "command": "next", "input": "voice"}
    ok = _event(data={**data, "heard_text": "x" * limit})
    too_long = _event(data={**data, "heard_text": "x" * (limit + 1)})
    response = _send(client, headers, ok, too_long)
    body = response.json()
    assert body["accepted"] == [ok["event_id"]]
    assert "longer than" in body["rejected"][0]["errors"][0]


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


def test_rejected_event_is_logged_as_error(
    client: TestClient, headers: dict[str, str], caplog: pytest.LogCaptureFixture
) -> None:
    bad = _event(event="button_clicked")
    with caplog.at_level(logging.ERROR, logger="app.routers.telemetry"):
        _send(client, headers, _event(), bad)
    [log] = caplog.records
    assert log.levelno == logging.ERROR
    message = log.getMessage()
    assert "button_clicked" in message
    assert bad["event_id"] in message
    assert "unknown event" in message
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
    data = {"artifact_id": "a1", "command": "next", "input": "voice"}
    event = _event(data={**data, "heard_text": heard})
    assert _send(client, headers, event, _event()).status_code == 200
    records = telemetry_store.read()
    assert len(records) == 2
    assert records[0].data["heard_text"] == heard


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
    names = config.telemetry.request_headers
    response = server_client.post(
        "/emit/user_logged_out", headers={**headers, names.client_system: header}
    )
    assert response.status_code == 200
    [record] = telemetry_store.read()
    assert record.client_system is None


def test_client_system_with_only_client_is_valid(
    client: TestClient, headers: dict[str, str]
) -> None:
    response = _send(client, headers, _event(client_system={"client": "website"}))
    assert response.status_code == 200


@pytest.mark.parametrize("field", ["os", "browser"])
def test_free_text_os_or_browser_rejected(
    client: TestClient, headers: dict[str, str], field: str
) -> None:
    response = _send(client, headers, _event(client_system={**SYSTEM, field: "iOS"}))
    assert response.status_code == 422
    assert f"client_system.{field} must be one of" in str(response.json())


def _player_state(**extra: Any) -> dict[str, Any]:
    return {"screen": "player", "player_state": "playing", "step_index": 0, **extra}


def test_client_screen_is_accepted_next_to_screen(
    client: TestClient, headers: dict[str, str], telemetry_store: TelemetryStore
) -> None:
    state = _player_state(client_screen="player_fullscreen")
    response = _send(client, headers, _event(state_before=state))
    assert response.status_code == 200
    [record] = telemetry_store.read()
    assert record.state_before == state


@pytest.mark.parametrize(
    ("changes", "error"),
    [
        ({"state_before": _player_state(client_screen=7)}, "client_screen must be"),
        (
            {"state_before": _player_state(client_screen="x" * 201)},
            "client_screen must be",
        ),
        (
            {
                "state_after": {
                    "player_state": "paused",
                    "step_index": 0,
                    "client_screen": "x",
                }
            },
            "state_after.client_screen is not a field",
        ),
    ],
    ids=["not-string", "too-long", "state-without-screen"],
)
def test_bad_client_screen_rejected(
    client: TestClient, headers: dict[str, str], changes: dict[str, Any], error: str
) -> None:
    response = _send(client, headers, _event(**changes))
    assert response.status_code == 422
    assert error in str(response.json())
