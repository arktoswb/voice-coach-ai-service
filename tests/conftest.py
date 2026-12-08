import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import CONFIGS_DIR, AppConfig, load_config
from app.main import create_app
from app.services.telemetry.store import TelemetryStore


@pytest.fixture
def config(tmp_path: Path) -> AppConfig:
    """The repo's configs, without reading the developer's .env, and with a DB
    in a temp folder, so tests never write to data/."""
    base = load_config(env_file=None)
    url = f"sqlite:///{tmp_path / 'test.db'}"
    return base.model_copy(
        update={"database": base.database.model_copy(update={"url": url})}
    )


@pytest.fixture
def telemetry_store(tmp_path: Path) -> TelemetryStore:
    """A telemetry store in a temp folder, so tests never write to data/."""
    return TelemetryStore(tmp_path / "telemetry.jsonl")


@pytest.fixture
def client(config: AppConfig, telemetry_store: TelemetryStore) -> Iterator[TestClient]:
    """A client of the app, started: the DB is migrated."""
    with TestClient(create_app(config, telemetry_store)) as client:
        yield client


@pytest.fixture
def configs_copy(tmp_path: Path) -> Path:
    """A writable copy of configs/ for tests that break it on purpose."""
    target = tmp_path / "configs"
    shutil.copytree(CONFIGS_DIR, target)
    return target


@pytest.fixture
def current_version(config: AppConfig) -> str:
    return config.versions.current.version
