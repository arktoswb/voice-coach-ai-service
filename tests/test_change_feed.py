import logging
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
from alembic import command
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.core.config import REPO_ROOT, AppConfig
from app.core.database import (
    Base,
    alembic_config,
    make_engine,
    make_session_factory,
    migration_connection,
    upgrade,
    utc_now,
)
from app.core.errors import ApiError
from app.main import create_app
from app.models import Change, ChangeFeedState, User
from app.models.change import UNTRACKED_TABLES, tracked_mappers
from app.services.change_feed import service
from tests.fakes import FakeSynthesizer, load_module

KEY = "test-analytics-key"


@pytest.fixture
def keyed(config: AppConfig) -> AppConfig:
    """The test config with the analytics key set."""
    name = config.change_feed.key_secret
    secrets = config.secrets.model_copy(update={name: SecretStr(KEY)})
    return config.model_copy(update={"secrets": secrets})


@pytest.fixture
def feed_client(keyed: AppConfig) -> Iterator[TestClient]:
    app = create_app(keyed, synthesizer=FakeSynthesizer())
    with TestClient(app) as client:
        yield client


@pytest.fixture
def feed_headers(keyed: AppConfig, headers: dict[str, str]) -> dict[str, str]:
    return {**headers, keyed.change_feed.key_header: KEY}


@pytest.fixture
def db(feed_client: TestClient) -> Iterator[Session]:
    """A session on the started app's DB."""
    factory = feed_client.app.state.session_factory  # type: ignore[attr-defined]
    with factory() as session:
        yield session


def _register(client: TestClient, headers: dict[str, str], name: str) -> int:
    response = client.post("/users", json={"name": name}, headers=headers)
    assert response.status_code == 201, response.text
    user_id: int = response.json()["user"]["id"]
    return user_id


def _changes(db: Session) -> list[Change]:
    return list(db.scalars(select(Change).order_by(Change.sequence)))


def test_integration_script(feed_client: TestClient, keyed: AppConfig) -> None:
    script = load_module(REPO_ROOT / "scripts" / "integration_tests" / "change_feed.py")
    script.run(feed_client, keyed)


def test_every_table_but_the_feeds_own_is_tracked() -> None:
    assert set(tracked_mappers()) == set(Base.metadata.tables) - UNTRACKED_TABLES


def test_no_key_set_answers_not_configured(
    client: TestClient, config: AppConfig, headers: dict[str, str]
) -> None:
    feed = config.change_feed
    response = client.get(
        "/analytics/snapshot", headers={**headers, feed.key_header: "x"}
    )
    assert response.status_code == feed.answers.not_configured.status
    assert response.json()["error"]["code"] == feed.answers.not_configured.code


def test_a_change_is_written_with_the_write_and_only_when_it_changes(
    feed_client: TestClient, headers: dict[str, str], keyed: AppConfig, db: Session
) -> None:
    user_id = _register(feed_client, headers, "Anna")
    settings = keyed.users.settings
    theme = next(t for t in settings.themes if t != settings.default_theme)
    auth = {**headers, "Authorization": f"Bearer {user_id}"}
    before = len(_changes(db))
    response = feed_client.patch(
        "/users/me/settings", json={"theme": theme}, headers=auth
    )
    assert response.status_code == 200, response.text
    users = [c for c in _changes(db)[before:] if c.entity == "users"]
    assert [(c.entity_id, c.operation) for c in users] == [(user_id, "upsert")]
    assert service.payload_of(users[0])["theme"] == theme  # type: ignore[index]

    user = db.get(User, user_id)
    assert user is not None
    count = len(_changes(db))
    user.theme = user.theme  # no net change
    db.commit()
    assert len(_changes(db)) == count


def test_a_failed_write_writes_no_change(
    feed_client: TestClient, headers: dict[str, str], db: Session
) -> None:
    _register(feed_client, headers, "Anna")
    count = len(_changes(db))
    db.add(User(name="anna", name_key="anna", theme="x", voice_id="x"))
    with pytest.raises(Exception, match="UNIQUE"):
        db.commit()
    db.rollback()
    assert len(_changes(db)) == count


def test_a_core_write_that_skips_the_feed_is_refused(
    feed_client: TestClient, headers: dict[str, str], db: Session
) -> None:
    user_id = _register(feed_client, headers, "Anna")
    with pytest.raises(RuntimeError, match="change feed"):
        db.execute(update(User).where(User.id == user_id).values(theme="x"))


def test_an_agent_call_is_in_the_feed(feed_client: TestClient, db: Session) -> None:
    from app.models import AgentCall

    call = AgentCall(
        agent="provider_check",
        route="r",
        provider="p",
        model="m",
        status="succeeded",
        latency_ms=1,
        input='{"question": "Why?"}',
        model_input="{}",
        source="script",
    )
    db.add(call)
    db.commit()
    [change] = [c for c in _changes(db) if c.entity == "agent_calls"]
    assert change.entity_id == call.id
    assert service.payload_of(change)["input"] == {"question": "Why?"}  # type: ignore[index]


def test_unacknowledged_changes_expire_and_the_reader_is_told(
    feed_client: TestClient,
    headers: dict[str, str],
    keyed: AppConfig,
    feed_headers: dict[str, str],
    db: Session,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _register(feed_client, headers, "Anna")
    latest = _changes(db)[-1].sequence
    retention = keyed.change_feed.retention
    soon = utc_now() + timedelta(days=retention.max_age_days) - timedelta(minutes=1)
    assert service.prune(db, keyed, soon) == 0

    later = utc_now() + timedelta(days=retention.max_age_days, minutes=1)
    with caplog.at_level(logging.DEBUG):
        assert service.prune(db, keyed, later) == latest
    assert [r.levelno for r in caplog.records if "fell behind" in r.message] == [
        retention.expired_log_level.number
    ]
    assert _changes(db) == []

    answer = keyed.change_feed.answers.fell_behind
    response = feed_client.get(
        "/analytics/changes", params={"after": 0}, headers=feed_headers
    )
    assert response.status_code == answer.status
    assert response.json()["error"]["code"] == answer.code
    snapshot = feed_client.get("/analytics/snapshot", headers=feed_headers).json()
    assert snapshot["as_of_sequence"] == latest
    response = feed_client.get(
        "/analytics/changes", params={"after": latest}, headers=feed_headers
    )
    assert response.status_code == 200
    assert response.json()["changes"] == []


def test_acknowledged_changes_are_kept_for_the_configured_time(
    feed_client: TestClient, headers: dict[str, str], keyed: AppConfig, db: Session
) -> None:
    retention = keyed.change_feed.retention.model_copy(
        update={"acknowledged_keep_seconds": 3600}
    )
    config = keyed.model_copy(
        update={
            "change_feed": keyed.change_feed.model_copy(update={"retention": retention})
        }
    )
    _register(feed_client, headers, "Anna")
    latest = _changes(db)[-1].sequence
    assert service.acknowledge(db, config, latest) == 0
    page = service.read(db, config, 0, None)
    assert page.changes[-1].sequence == latest

    in_an_hour = utc_now() + timedelta(seconds=3601)
    assert service.prune(db, config, in_an_hour) == latest
    with pytest.raises(ApiError) as error:
        service.read(db, config, 0, None)
    assert error.value.answer == config.change_feed.answers.fell_behind


def test_sequence_numbers_are_not_reused_after_a_prune(
    feed_client: TestClient, headers: dict[str, str], keyed: AppConfig, db: Session
) -> None:
    _register(feed_client, headers, "Anna")
    latest = _changes(db)[-1].sequence
    service.acknowledge(db, keyed, latest)
    _register(feed_client, headers, "Ben")
    assert _changes(db)[0].sequence == latest + 1


def test_telemetry_resent_is_stored_once(
    feed_client: TestClient, headers: dict[str, str], db: Session
) -> None:
    event: dict[str, Any] = {
        "event_id": "0b6f1c1e-6a3e-4f5e-9d7c-2f7f6a2a4b10",
        "event": "screen_viewed",
        "client_system": {"client": "website"},
        "time_user": "2026-12-07T10:00:00+01:00",
        "session_id": "s_1",
    }
    for _ in range(2):
        response = feed_client.post(
            "/telemetry/events", json={"events": [event, event]}, headers=headers
        )
        assert response.status_code == 200, response.text
    stored = feed_client.app.state.telemetry_store.read()  # type: ignore[attr-defined]
    assert [str(r.event_id) for r in stored] == [event["event_id"]]
    changes = [c for c in _changes(db) if c.entity == "telemetry_events"]
    assert len(changes) == 1
    payload = service.payload_of(changes[0])
    assert payload is not None
    assert payload["time_user"] == "2026-12-07T10:00:00+01:00"


def test_rows_from_before_the_feed_send_a_new_reader_to_the_snapshot(
    config: AppConfig,
) -> None:
    engine = make_engine(config.database.resolved_url)
    alembic = alembic_config()
    with migration_connection(engine) as connection:
        alembic.attributes["connection"] = connection
        command.upgrade(alembic, "0007")
        connection.exec_driver_sql(
            "INSERT INTO users (name, name_key, created_at, theme, voice_id) "
            "VALUES ('Anna', 'anna', '2026-12-01 00:00:00', 'light', 'v')"
        )
    upgrade(engine)
    with make_session_factory(engine)() as db:
        state = db.get(ChangeFeedState, 1)
        assert state is not None and state.deleted_through == 1
        with pytest.raises(ApiError) as error:
            service.read(db, config, 0, None)
        assert error.value.answer == config.change_feed.answers.fell_behind
        assert service.snapshot_start(db)[0] == 1
        db.add(User(name="Ben", name_key="ben", theme="light", voice_id="v"))
        db.commit()
        assert [c.sequence for c in service.read(db, config, 1, None).changes] == [2]
    engine.dispose()
