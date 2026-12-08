import json
from typing import Any

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from app.core.config import AppConfig
from app.core.database import Base, make_engine, upgrade
from app.services.telemetry.store import TelemetryStore


@pytest.fixture
def headers(config: AppConfig, current_version: str) -> dict[str, str]:
    check = config.api.version_check
    telemetry = config.telemetry.contract.request_headers
    return {
        check.requested_api_version_header: current_version,
        check.client_version_header: "9.9.9",
        telemetry.session_id: "s_1",
        telemetry.client_system: json.dumps({"client": "website"}),
        telemetry.time_user: "2026-12-07T10:00:00+01:00",
    }


def _register(client: TestClient, headers: dict[str, str], name: str) -> Any:
    response = client.post("/users", json={"name": name}, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


def _auth(headers: dict[str, str], token: str) -> dict[str, str]:
    return {**headers, "Authorization": f"Bearer {token}"}


def _events(store: TelemetryStore) -> list[tuple[str, str | None]]:
    return [(r.event, r.user_id) for r in store.read()]


def test_migrations_match_models(engine: Engine) -> None:
    """Tables, columns, indexes and foreign keys, as autogenerate sees them."""
    with engine.connect() as connection:
        context = MigrationContext.configure(connection)
        assert compare_metadata(context, Base.metadata) == []


@pytest.fixture
def engine(config: AppConfig) -> Engine:
    engine = make_engine(config.database.resolved_url)
    upgrade(engine)
    return engine


def test_foreign_keys_are_on_after_migrations(engine: Engine) -> None:
    with engine.connect() as connection:
        assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1


def test_register_gives_defaults_and_logs_in(
    client: TestClient,
    headers: dict[str, str],
    config: AppConfig,
    telemetry_store: TelemetryStore,
) -> None:
    body = _register(client, headers, "  Anna ")
    user = body["user"]
    assert user["name"] == "Anna"
    assert user["settings"] == {
        "theme": config.users.settings.default_theme,
        "voice_id": config.coach_voices.default,
    }
    assert user["created_at"].endswith("Z") or "+00:00" in user["created_at"]
    assert body["token"]
    [record] = telemetry_store.read()
    assert (record.event, record.user_id) == ("user_registered", str(user["id"]))
    assert record.session_id == "s_1"
    assert record.client_version == "9.9.9"


@pytest.mark.parametrize("name", ["", "   ", "x" * 41])
def test_register_rejects_bad_name(
    client: TestClient, headers: dict[str, str], name: str
) -> None:
    response = client.post("/users", json={"name": name}, headers=headers)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "user_name_invalid"


def test_register_rejects_taken_name_ignoring_case(
    client: TestClient, headers: dict[str, str]
) -> None:
    _register(client, headers, "Ödön")
    response = client.post("/users", json={"name": "öDÖN"}, headers=headers)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "user_name_taken"


def test_list_users_oldest_first(client: TestClient, headers: dict[str, str]) -> None:
    assert client.get("/users", headers=headers).json() == {"users": []}
    first = _register(client, headers, "Bea")["user"]
    second = _register(client, headers, "Al")["user"]
    users = client.get("/users", headers=headers).json()["users"]
    assert [u["id"] for u in users] == [first["id"], second["id"]]
    assert set(users[0]) == {"id", "name", "created_at"}


def test_login_and_logout(
    client: TestClient, headers: dict[str, str], telemetry_store: TelemetryStore
) -> None:
    user_id = _register(client, headers, "Anna")["user"]["id"]
    response = client.post("/auth/login", json={"user_id": user_id}, headers=headers)
    assert response.status_code == 200
    token = response.json()["token"]
    assert response.json()["user"]["id"] == user_id

    settings = client.get("/users/me/settings", headers=_auth(headers, token))
    assert settings.status_code == 200

    response = client.post("/auth/logout", headers=_auth(headers, token))
    assert response.status_code == 204

    uid = str(user_id)
    assert _events(telemetry_store) == [
        ("user_registered", uid),
        ("user_logged_in", uid),
        ("user_logged_out", uid),
    ]


def test_login_unknown_user(client: TestClient, headers: dict[str, str]) -> None:
    response = client.post("/auth/login", json={"user_id": 999}, headers=headers)
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "user_not_found"


# No token, not a token, a user that does not exist, a number too big for the DB.
@pytest.mark.parametrize("token", [None, "wrong", "999", "9" * 30])
def test_endpoints_need_login(
    client: TestClient, headers: dict[str, str], token: str | None
) -> None:
    sent = _auth(headers, token) if token else headers
    for response in [
        client.get("/users/me/settings", headers=sent),
        client.patch("/users/me/settings", json={}, headers=sent),
        client.post("/auth/logout", headers=sent),
    ]:
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "not_logged_in"


def test_update_settings(
    client: TestClient,
    headers: dict[str, str],
    config: AppConfig,
    telemetry_store: TelemetryStore,
) -> None:
    body = _register(client, headers, "Anna")
    auth = _auth(headers, body["token"])
    before = body["user"]["settings"]
    theme = config.users.settings.themes[-1]
    voice = config.coach_voices.ids[-1]

    response = client.patch("/users/me/settings", json={"theme": theme}, headers=auth)
    assert response.json() == {"theme": theme, "voice_id": before["voice_id"]}
    response = client.patch(
        "/users/me/settings", json={"voice_id": voice}, headers=auth
    )
    assert response.json() == {"theme": theme, "voice_id": voice}
    assert client.get("/users/me/settings", headers=auth).json() == response.json()

    # Saving the same values changes nothing and emits nothing.
    client.patch("/users/me/settings", json={"theme": theme}, headers=auth)
    changes = [r for r in telemetry_store.read() if r.event == "settings_changed"]
    assert [r.data for r in changes] == [
        {
            "theme_before": before["theme"],
            "theme_after": theme,
            "voice_id_before": before["voice_id"],
            "voice_id_after": before["voice_id"],
        },
        {
            "theme_before": theme,
            "theme_after": theme,
            "voice_id_before": before["voice_id"],
            "voice_id_after": voice,
        },
    ]


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"theme": "pink"}, "theme_unknown"),
        ({"voice_id": "nobody"}, "voice_unknown"),
    ],
)
def test_update_settings_rejects_unknown_values(
    client: TestClient, headers: dict[str, str], change: dict[str, str], code: str
) -> None:
    auth = _auth(headers, _register(client, headers, "Anna")["token"])
    response = client.patch("/users/me/settings", json=change, headers=auth)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == code
    assert response.json()["error"]["accepted"]
