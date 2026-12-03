import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import CONFIGS_DIR, AppConfig, load_config
from app.main import create_app


@pytest.fixture
def config() -> AppConfig:
    """The repo's configs, without reading the developer's .env."""
    return load_config(env_file=None)


@pytest.fixture
def client(config: AppConfig) -> TestClient:
    return TestClient(create_app(config))


@pytest.fixture
def configs_copy(tmp_path: Path) -> Path:
    """A writable copy of configs/ for tests that break it on purpose."""
    target = tmp_path / "configs"
    shutil.copytree(CONFIGS_DIR, target)
    return target


@pytest.fixture
def current_version(config: AppConfig) -> str:
    return config.versions.current.version
