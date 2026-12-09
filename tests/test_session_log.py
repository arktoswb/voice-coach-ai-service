from typing import Any

from fastapi.testclient import TestClient

from app.core.config import REPO_ROOT, AppConfig
from app.models import SessionLog, User
from app.services.telemetry.store import TelemetryStore
from tests.fakes import load_module


def _login(client: TestClient, headers: dict[str, str], name: str) -> dict[str, str]:
    response = client.post("/users", json={"name": name}, headers=headers)
    assert response.status_code == 201, response.text
    return {**headers, "Authorization": f"Bearer {response.json()['token']}"}


def _artifact(client: TestClient, auth: dict[str, str]) -> int:
    content = {"title": "Stretch", "steps": ["Reach up. 30 seconds"]}
    response = client.post("/artifacts", json=content, headers=auth)
    assert response.status_code == 201, response.text
    artifact_id: int = response.json()["artifact"]["id"]
    return artifact_id


def _session(artifact_id: int, **changes: Any) -> dict[str, Any]:
    return {
        "artifact_id": artifact_id,
        "started_at": "2026-12-09T07:00:00+01:00",
        "duration_seconds": 300,
        "steps": [0, 0],
        **changes,
    }


def test_integration_script(client: TestClient, config: AppConfig) -> None:
    script = load_module(REPO_ROOT / "scripts" / "integration_tests" / "session_log.py")
    script.run(client, config)


def test_start_time_is_answered_in_utc(
    client: TestClient, headers: dict[str, str]
) -> None:
    auth = _login(client, headers, "Anna")
    row = client.post(
        "/session-log", json=_session(_artifact(client, auth)), headers=auth
    ).json()
    assert row["started_at"] in ("2026-12-09T06:00:00Z", "2026-12-09T06:00:00+00:00")


def test_another_users_artifact_cannot_be_logged(
    client: TestClient, headers: dict[str, str], config: AppConfig
) -> None:
    artifact_id = _artifact(client, _login(client, headers, "Anna"))
    other = _login(client, headers, "Ben")
    response = client.post("/session-log", json=_session(artifact_id), headers=other)
    assert response.status_code == 404
    assert response.json()["error"]["code"] == config.artifacts.answers.not_found.code
    assert client.get("/session-log", headers=other).json() == {"sessions": []}


def test_limits_come_from_config(
    client: TestClient, headers: dict[str, str], config: AppConfig
) -> None:
    auth = _login(client, headers, "Anna")
    artifact_id = _artifact(client, auth)
    limits = config.session_log.limits
    at_limit = _session(
        artifact_id,
        duration_seconds=limits.max_duration_seconds,
        steps=[0] * limits.max_steps_done,
    )
    assert client.post("/session-log", json=at_limit, headers=auth).status_code == 201
    over = {**at_limit, "duration_seconds": limits.max_duration_seconds + 1}
    response = client.post("/session-log", json=over, headers=auth)
    assert response.status_code == 422
    assert response.json()["error"]["max_duration_seconds"] == (
        limits.max_duration_seconds
    )


def test_endpoints_need_login(client: TestClient, headers: dict[str, str]) -> None:
    for response in [
        client.get("/session-log", headers=headers),
        client.post("/session-log", json=_session(1), headers=headers),
        client.delete("/session-log/1", headers=headers),
    ]:
        assert response.status_code == 401


def test_events(
    client: TestClient, headers: dict[str, str], telemetry_store: TelemetryStore
) -> None:
    auth = _login(client, headers, "Anna")
    artifact_id = _artifact(client, auth)
    row = client.post("/session-log", json=_session(artifact_id), headers=auth).json()
    client.delete(f"/session-log/{row['id']}", headers=auth)
    records = [r for r in telemetry_store.read() if r.event.startswith("session_log")]
    assert [(r.event, r.event_data) for r in records] == [
        (
            "session_logged",
            {
                "session_log_id": str(row["id"]),
                "artifact_id": str(artifact_id),
                "duration_seconds": 300,
                "steps_done": 2,
            },
        ),
        ("session_log_deleted", {"session_log_id": str(row["id"])}),
    ]


def test_rows_go_with_their_user(client: TestClient, headers: dict[str, str]) -> None:
    auth = _login(client, headers, "Anna")
    client.post("/session-log", json=_session(_artifact(client, auth)), headers=auth)
    factory = client.app.state.session_factory  # type: ignore[attr-defined]
    with factory() as db:
        db.delete(db.get(User, 1))
        db.commit()
        assert db.query(SessionLog).count() == 0
