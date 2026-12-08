from datetime import date

import pytest
from fastapi import APIRouter, Request
from fastapi.testclient import TestClient

from app.core.config import (
    AppConfig,
    VersionEntry,
    VersionsConfig,
    VersionStatus,
)
from app.core.versioning import check_api_version
from app.main import create_app


def _entry(version: str, status: VersionStatus) -> VersionEntry:
    released = None if status is VersionStatus.DEVELOPMENT else date(2026, 1, 1)
    return VersionEntry(
        version=version,
        status=status,
        released_on=released,
        changes=["x"],
        compatibility="x",
    )


@pytest.fixture
def versions() -> VersionsConfig:
    return VersionsConfig(
        rules=[],
        versions=[
            _entry("0.1.0", VersionStatus.RELEASED),
            _entry("0.2.0", VersionStatus.RELEASED),
            _entry("0.3.0", VersionStatus.DEVELOPMENT),
        ],
    )


@pytest.mark.parametrize(
    ("requested_version", "expected"),
    [
        (None, "api_version_missing"),
        ("", "api_version_missing"),
        ("1.0", "api_version_invalid"),
        ("0.1.0\n", "api_version_invalid"),
        ("v0.2.0", "api_version_invalid"),
        ("9.9.9", "api_version_unknown"),
        ("0.1.0", None),
        ("0.2.0", None),
        ("0.3.0", None),
    ],
)
def test_rules(
    config: AppConfig,
    versions: VersionsConfig,
    requested_version: str | None,
    expected: str | None,
) -> None:
    answer = check_api_version(requested_version, versions, config.api.version_check)
    assert (answer.code if answer else None) == expected


@pytest.fixture
def app_client(config: AppConfig, versions: VersionsConfig) -> TestClient:
    app = create_app(config.model_copy(update={"versions": versions}))
    router = APIRouter()

    @router.get("/ping")
    def ping(request: Request) -> dict[str, str | None]:
        return {
            "api_version": request.state.api_version,
            "client_version": request.state.client_version,
        }

    app.include_router(router)
    return TestClient(app)


def test_served_api_version_passes(app_client: TestClient, config: AppConfig) -> None:
    check = config.api.version_check
    response = app_client.get(
        "/ping", headers={check.requested_api_version_header: "0.2.0"}
    )
    assert response.status_code == 200
    assert response.headers[check.service_api_version_header] == "0.3.0"


def test_unknown_api_version_rejected(
    app_client: TestClient, config: AppConfig
) -> None:
    check = config.api.version_check
    response = app_client.get(
        "/ping", headers={check.requested_api_version_header: "0.0.9"}
    )
    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == "api_version_unknown"
    assert error["accepted_api_versions"] == ["0.1.0", "0.2.0", "0.3.0"]
    assert response.headers[check.service_api_version_header] == "0.3.0"


def test_missing_version_rejected(app_client: TestClient) -> None:
    response = app_client.get("/ping")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "api_version_missing"


def test_exempt_path_needs_no_version(app_client: TestClient) -> None:
    assert app_client.get("/health").status_code == 200


def test_cors_preflight_not_blocked(app_client: TestClient) -> None:
    response = app_client.options(
        "/ping",
        headers={
            "Origin": "http://localhost:3000",
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "x-api-version, x-client-version",
        },
    )
    assert response.status_code == 200


def test_client_version_recorded_not_checked(
    app_client: TestClient, config: AppConfig
) -> None:
    check = config.api.version_check
    response = app_client.get(
        "/ping",
        headers={
            check.requested_api_version_header: "0.2.0",
            check.client_version_header: "website 7.4.1-beta",
        },
    )
    assert response.status_code == 200
    assert response.json() == {
        "api_version": "0.2.0",
        "client_version": "website 7.4.1-beta",
    }
