from fastapi.testclient import TestClient

from app.core.config import AppConfig


def test_health(client: TestClient, config: AppConfig, current_version: str) -> None:
    response = client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["service"] == config.server.service_name
    assert body["api_version"] == current_version
    assert response.headers[config.api.version_check.service_api_version_header] == (
        current_version
    )
