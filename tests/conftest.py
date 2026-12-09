import copy
import json
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.core.config import CONFIGS_DIR, AppConfig, load_config
from app.core.database import make_engine, make_session_factory
from app.main import create_app
from app.services.telemetry.store import TelemetryStore
from tests.fakes import FakeSynthesizer


def _variant(id: str, route: str | None, settings: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": id,
        "description": "A test variant.",
        "route": route,
        "settings": settings,
        "prompt_variant": None,
    }


def _experiment(id: str, agent: str, variant: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": id,
        "description": "A test experiment.",
        "agent": agent,
        "enabled": False,
        "variants": [variant],
    }


# The experiments tests run with, in place of the repo's, so that the repo's
# experiments.json can change freely. All disabled: a test enables the one it
# needs.
TEST_EXPERIMENTS = [
    _experiment(
        "provider_check_effort",
        "provider_check",
        _variant(
            "high_effort",
            None,
            {"use_default_effort": False, "reasoning_effort": "high"},
        ),
    ),
    *(
        _experiment(
            f"{agent}_low_route", agent, _variant("low_route", "openai_low", {})
        )
        for agent in ("create_artifact", "remake_artifact")
    ),
]


@pytest.fixture
def configs_copy(tmp_path: Path) -> Path:
    """A writable copy of configs/, with TEST_EXPERIMENTS, for tests that change
    it."""
    target = tmp_path / "configs"
    shutil.copytree(CONFIGS_DIR, target)
    path = target / "providers" / "experiments.json"
    data = json.loads(path.read_text())
    data["experiments"] = copy.deepcopy(TEST_EXPERIMENTS)
    path.write_text(json.dumps(data))
    return target


@pytest.fixture
def config(tmp_path: Path, configs_copy: Path) -> AppConfig:
    """The repo's configs with TEST_EXPERIMENTS, without reading the
    developer's .env, and with a DB and speech cache in a temp folder, so tests
    never write to data/."""
    base = load_config(configs_copy, env_file=None)
    url = f"sqlite:///{tmp_path / 'test.db'}"
    cache = base.speech.cache.model_copy(
        update={"folder": str(tmp_path / "speech_cache")}
    )
    return base.model_copy(
        update={
            "database": base.database.model_copy(update={"url": url}),
            "speech": base.speech.model_copy(update={"cache": cache}),
        }
    )


@pytest.fixture
def telemetry_store(config: AppConfig) -> Iterator[TelemetryStore]:
    """The telemetry store on the test DB, to read what the app stored."""
    engine = make_engine(config.database.resolved_url)
    yield TelemetryStore(config, make_session_factory(engine))
    engine.dispose()


@pytest.fixture
def synthesizer() -> FakeSynthesizer:
    """Text to speech for the app in tests, in place of Google."""
    return FakeSynthesizer()


@pytest.fixture
def client(
    config: AppConfig, telemetry_store: TelemetryStore, synthesizer: FakeSynthesizer
) -> Iterator[TestClient]:
    """A client of the app, started: the DB is migrated."""
    app = create_app(config, telemetry_store, synthesizer=synthesizer)
    with TestClient(app) as client:
        yield client


@pytest.fixture
def current_version(config: AppConfig) -> str:
    return config.versions.current.version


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
