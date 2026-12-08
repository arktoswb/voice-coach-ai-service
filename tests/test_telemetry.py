import json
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
        "state_after": {"screen": "player", "player_state": "paused", "step_index": 3},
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
        (
            {"client_system": {**SYSTEM, "gpu": "x"}},
            "client_system.gpu is not a field here",
        ),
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
            "state_before.screen must be one of",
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
    ingest = config.telemetry.contract.ingest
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
    names = config.telemetry.contract.request_headers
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
    assert record.emitter == config.telemetry.contract.server_emitter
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
        else:
            required = field.from_client is FromClient.REQUIRED
            assert client_fields[name].is_required() == required, name


def _edit_telemetry(configs: Path, name: str, change: Any) -> None:
    path = configs / "telemetry" / name
    data = json.loads(path.read_text())
    change(data)
    path.write_text(json.dumps(data))


def _first_event(data: dict[str, Any]) -> dict[str, Any]:
    event: dict[str, Any] = data["events"][0]
    return event


def _event_named(name: str) -> Any:
    def find(data: dict[str, Any]) -> dict[str, Any]:
        event: dict[str, Any] = next(e for e in data["events"] if e["name"] == name)
        return event

    return find


_player_command = _event_named("player_command")
_login_viewed = _event_named("user_logged_in")
_reserved = {"type": "string", "description": ""}


@pytest.mark.parametrize(
    ("name", "change"),
    [
        ("events.json", lambda d: d["events"].append(d["events"][0])),
        ("events.json", lambda d: _first_event(d).update(name="Bad-Name")),
        ("events.json", lambda d: _first_event(d).update(emitted_by=["fridge"])),
        (
            "events.json",
            lambda d: _first_event(d)["data"]["required"].append("no_such_field"),
        ),
        (
            "events.json",
            lambda d: _first_event(d)["state_after"].update(screens=["nowhere"]),
        ),
        (
            "events.json",
            lambda d: _first_event(d)["data"].update(optional=["restored"]),
        ),
        (
            "events.json",
            lambda d: _player_command(d)["state_before"]["required"].append("theme"),
        ),
        (
            "events.json",
            lambda d: _first_event(d)["state_after"]["required"].append("artifact_id"),
        ),
        (
            "events.json",
            lambda d: _login_viewed(d).update(
                state_before={"screens": ["login"], "required": []}
            ),
        ),
        ("contract.json", lambda d: d["emitters"][1].update(is_client=False)),
        ("contract.json", lambda d: d["emitters"][0].update(is_client=True)),
        ("screens/player.json", lambda d: d["fields"].update(screen=_reserved)),
        ("screens/player.json", lambda d: d["fields"].update(client_screen=_reserved)),
        ("client_system.json", lambda d: d["fields"].update(client=_reserved)),
        (
            "data_fields.json",
            lambda d: d["fields"].update(x={"type": "enum", "description": ""}),
        ),
        (
            "data_fields.json",
            lambda d: d["fields"]["step_count"].update(max_length=5),
        ),
    ],
    ids=[
        "duplicate-event",
        "bad-name",
        "unknown-emitter",
        "unknown-data-field",
        "unknown-screen",
        "data-field-twice",
        "required-field-not-on-screen",
        "required-field-not-on-every-screen",
        "state-on-server-event",
        "two-servers",
        "no-server",
        "screen-reserved",
        "client-screen-reserved",
        "client-reserved",
        "enum-without-values",
        "max-length-on-integer",
    ],
)
def test_telemetry_config_rules_enforced(
    configs_copy: Path, name: str, change: Any
) -> None:
    _edit_telemetry(configs_copy, name, change)
    with pytest.raises(ConfigError, match="configs/telemetry/"):
        load_config(configs_copy, env_file=None)


def test_stray_file_in_telemetry_folder_is_read(configs_copy: Path) -> None:
    (configs_copy / "telemetry" / "screens" / "broken.json").write_text("{}")
    with pytest.raises(ConfigError, match="configs/telemetry/"):
        load_config(configs_copy, env_file=None)


def test_screens_are_read_from_one_file_each(config: AppConfig) -> None:
    folder = config.telemetry.contract.doc_path.parents[1] / "configs" / "telemetry"
    on_disk = {p.stem for p in (folder / "screens").glob("*.json")}
    assert set(config.telemetry.screens) == on_disk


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
            "state_after.screen must be one of",
        ),
    ],
    ids=["not-string", "too-long", "no-screen"],
)
def test_bad_client_screen_rejected(
    client: TestClient, headers: dict[str, str], changes: dict[str, Any], error: str
) -> None:
    response = _send(client, headers, _event(**changes))
    assert response.status_code == 422
    assert error in str(response.json())


def test_state_may_hold_any_field_of_its_screen(
    client: TestClient, headers: dict[str, str]
) -> None:
    state = _player_state(shuffle=True, artifact_id="a1")
    assert _send(client, headers, _event(state_before=state)).status_code == 200


def test_state_rejects_field_of_another_screen(
    client: TestClient, headers: dict[str, str]
) -> None:
    response = _send(client, headers, _event(state_before=_player_state(theme="x")))
    assert response.status_code == 422
    assert "state_before.theme is not a field here" in str(response.json())


def test_any_screen_state_is_checked_against_the_screen_sent(
    client: TestClient, headers: dict[str, str]
) -> None:
    def viewed(after: dict[str, Any]) -> dict[str, Any]:
        return _event(
            event="screen_viewed",
            state_before={"screen": "artifact_list", "artifact_count": 2},
            state_after=after,
            data={},
        )

    ok = viewed({"screen": "artifact", "artifact_id": "a1", "ai_can_read": True})
    bad = viewed({"screen": "settings", "artifact_id": "a1"})
    body = _send(client, headers, ok, bad).json()
    assert body["accepted"] == [ok["event_id"]]
    assert "state_after.artifact_id is not a field here" in str(body["rejected"])
