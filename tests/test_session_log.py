from alembic import command
from fastapi.testclient import TestClient

from app.core.config import REPO_ROOT, AppConfig
from app.core.database import (
    alembic_config,
    make_engine,
    make_session_factory,
    migration_connection,
    upgrade,
)
from app.models import AnalyticsChange, SessionLog, User
from app.services.records import session_log as service
from app.services.telemetry.store import TelemetryStore
from tests.fakes import load_module


def _login(client: TestClient, headers: dict[str, str], name: str) -> dict[str, str]:
    response = client.post("/users", json={"name": name}, headers=headers)
    assert response.status_code == 201, response.text
    return {**headers, "Authorization": f"Bearer {response.json()['token']}"}


def test_integration_script(client: TestClient, config: AppConfig) -> None:
    script = load_module(REPO_ROOT / "scripts" / "integration_tests" / "session_log.py")
    script.run(client, config)


def test_text_limit_comes_from_config(
    client: TestClient, headers: dict[str, str], config: AppConfig
) -> None:
    auth = _login(client, headers, "Anna")
    limit = config.session_log.text_max_length
    ok = client.post("/session-log", json={"text": "x" * limit}, headers=auth)
    assert ok.status_code == 201
    response = client.post(
        "/session-log", json={"text": "x" * (limit + 1)}, headers=auth
    )
    assert response.status_code == 422
    assert response.json()["error"]["max_length"] == limit


def test_endpoints_need_login(client: TestClient, headers: dict[str, str]) -> None:
    body = {"text": "Yoga"}
    for response in [
        client.get("/session-log", headers=headers),
        client.post("/session-log", json=body, headers=headers),
        client.put("/session-log/1", json=body, headers=headers),
        client.delete("/session-log/1", headers=headers),
    ]:
        assert response.status_code == 401


def test_events_and_changes(
    client: TestClient, headers: dict[str, str], telemetry_store: TelemetryStore
) -> None:
    auth = _login(client, headers, "Anna")
    entry = client.post("/session-log", json={"text": "Yoga"}, headers=auth).json()
    path = f"/session-log/{entry['id']}"
    edited = client.put(path, json={"text": "Long yoga"}, headers=auth).json()
    # The same text again changes nothing.
    again = client.put(path, json={"text": " Long yoga "}, headers=auth)
    assert again.json() == edited
    client.delete(path, headers=auth)

    entry_id = str(entry["id"])
    records = [r for r in telemetry_store.read() if r.event.startswith("session_log")]
    assert [(r.event, r.event_data) for r in records] == [
        ("session_logged", {"session_log_id": entry_id, "text": "Yoga"}),
        (
            "session_log_updated",
            {
                "session_log_id": entry_id,
                "text_before": "Yoga",
                "text_after": "Long yoga",
            },
        ),
        ("session_log_deleted", {"session_log_id": entry_id}),
    ]
    factory = client.app.state.session_factory  # type: ignore[attr-defined]
    with factory() as db:
        changes = (
            db.query(AnalyticsChange)
            .filter_by(entity="session_logs")
            .order_by(AnalyticsChange.sequence)
            .all()
        )
        assert [c.operation for c in changes] == ["upsert", "upsert", "delete"]


def test_rows_go_with_their_user(client: TestClient, headers: dict[str, str]) -> None:
    auth = _login(client, headers, "Anna")
    client.post("/session-log", json={"text": "Yoga"}, headers=auth)
    factory = client.app.state.session_factory  # type: ignore[attr-defined]
    with factory() as db:
        db.delete(db.get(User, 1))
        db.commit()
        assert db.query(SessionLog).count() == 0


def test_migration_turns_sessions_into_text(config: AppConfig) -> None:
    engine = make_engine(config.database.resolved_url)
    alembic = alembic_config()
    with migration_connection(engine) as connection:
        alembic.attributes["connection"] = connection
        command.upgrade(alembic, "0008")
        connection.exec_driver_sql(
            "INSERT INTO users (id, name, name_key, created_at, theme, voice_id) "
            "VALUES (1, 'Anna', 'anna', '2026-12-01 00:00:00', 'light', 'v')"
        )
        for row_id in (1, 2):
            connection.exec_driver_sql(
                "INSERT INTO session_logs (id, user_id, created_at, artifact_id, "
                "artifact_title, started_at, duration_seconds, steps) VALUES "
                "(?, 1, '2026-12-02 00:00:00', 7, 'Yoga', '2026-12-02 00:00:00', 60, "
                """'[{"text": "Reach up", "seconds": 30}, {"text": "Rest"}]')""",
                (row_id,),
            )
        connection.exec_driver_sql("DELETE FROM session_logs WHERE id = 2")
    upgrade(engine)
    with make_session_factory(engine)() as db:
        user = db.get_one(User, 1)
        [entry] = service.list_entries(db, user)
        assert entry.text == "Yoga\nReach up\nRest"
        assert entry.updated_at == entry.created_at
        # The id of the deleted row is not given again.
        assert service.add(db, config, user, "New").id == 3
    engine.dispose()
