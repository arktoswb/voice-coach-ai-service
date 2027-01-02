"""scripts/user_data_migration/export_event_details.py"""

import json
from pathlib import Path

from fastapi.testclient import TestClient

from app.core.config import REPO_ROOT, AppConfig
from app.services.telemetry.events import TelemetryRecord
from app.services.telemetry.store import TelemetryStore
from tests.fakes import load_module

SCRIPT = load_module(
    REPO_ROOT / "scripts" / "user_data_migration" / "export_event_details.py"
)


def test_export_tells_what_the_events_do(
    client: TestClient,
    headers: dict[str, str],
    config: AppConfig,
    telemetry_store: TelemetryStore,
    tmp_path: Path,
) -> None:
    login = client.post("/users", json={"name": "Anna"}, headers=headers).json()
    auth = {**headers, "Authorization": f"Bearer {login['token']}"}
    content = {"title": "Yoga", "steps": ["Plank", "Squats"]}
    created = client.post("/artifacts", json=content, headers=auth).json()
    artifact_id = str(created["artifact"]["id"])
    url = f"/artifacts/{artifact_id}"
    for change in ({"title": "Abs"}, {"steps": ["Squats", "Plank"]}):
        content |= change
        client.put(url, json=content, headers=auth)
    # Not a change of the content.
    client.put(f"{url}/ai-access", json={"ai_can_read": False}, headers=auth)
    client.post("/session-log", json={"text": "Done"}, headers=auth)

    file = tmp_path / "export.json"
    assert SCRIPT.main([str(file)], config) == 0
    found = json.loads(file.read_text("utf-8"))
    updates = [r for r in telemetry_store.read() if r.event == "artifact_updated"]
    assert len(updates) == 2
    assert found["artifact_changes"][artifact_id] == [
        {
            "task_id": None,
            **{k: v for k, v in u.event_data.items() if k != "artifact_id"},
        }
        for u in updates
    ]
    assert found["artifact_titles"] == {artifact_id: "Abs"}
    assert list(found["session_log_texts"].values()) == ["Done"]


def test_export_waits_for_old_events_to_be_read(
    client: TestClient,
    headers: dict[str, str],
    config: AppConfig,
    telemetry_store: TelemetryStore,
    tmp_path: Path,
) -> None:
    client.post("/users", json={"name": "Anna"}, headers=headers)
    [record] = telemetry_store.read()
    old = TelemetryRecord.model_validate(
        {**record.model_dump(), "event_id": "0" * 32, "event": "no_longer_an_event"}
    )
    telemetry_store.append([old])
    file = tmp_path / "export.json"
    assert SCRIPT.main([str(file)], config) == 1
    assert not file.exists()
