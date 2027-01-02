import json
import logging
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
from alembic import command
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import delete as sa_delete
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import REPO_ROOT, AppConfig, ConfigError
from app.core.database import (
    alembic_config,
    make_engine,
    make_session_factory,
    migration_connection,
    upgrade,
    utc_now,
)
from app.core.errors import ApiError
from app.main import create_app
from app.models import AnalyticsChange, AnalyticsFeedState, User
from app.services.agents.core import run_agent
from app.services.analytics_change_feed import service
from app.services.analytics_change_feed.recorder import check_entities
from app.services.artifacts import service as artifacts
from app.services.artifacts.document import ArtifactContent
from app.services.users import service as users
from tests.fakes import FakeProvider, FakeSynthesizer, load_module

KEY = "test-analytics-key"


@pytest.fixture
def keyed(config: AppConfig) -> AppConfig:
    """The test config with the analytics key set."""
    name = config.analytics_change_feed.key_secret
    secrets = config.secrets.model_copy(update={name: SecretStr(KEY)})
    return config.model_copy(update={"secrets": secrets})


@pytest.fixture
def feed_client(keyed: AppConfig) -> Iterator[TestClient]:
    app = create_app(keyed, synthesizer=FakeSynthesizer())
    with TestClient(app) as client:
        yield client


@pytest.fixture
def feed_headers(keyed: AppConfig, headers: dict[str, str]) -> dict[str, str]:
    return {**headers, keyed.analytics_change_feed.key_header: KEY}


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


def _changes(db: Session) -> list[AnalyticsChange]:
    return list(db.scalars(select(AnalyticsChange).order_by(AnalyticsChange.sequence)))


def test_integration_script(feed_client: TestClient, keyed: AppConfig) -> None:
    script = load_module(
        REPO_ROOT / "scripts" / "integration_tests" / "analytics_change_feed.py"
    )
    script.run(feed_client, keyed)


def test_no_key_set_answers_not_configured(
    client: TestClient, config: AppConfig, headers: dict[str, str]
) -> None:
    feed = config.analytics_change_feed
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
    assert [(c.entity_id, c.operation) for c in users] == [(str(user_id), "upsert")]
    assert service.payload_of(users[0])["theme"] == theme  # type: ignore[index]

    count = len(_changes(db))
    response = feed_client.patch(
        "/users/me/settings", json={"theme": theme}, headers=auth
    )
    assert response.status_code == 200, response.text
    assert len(_changes(db)) == count, "a save that changes nothing records nothing"


def test_overlapping_settings_changes_record_the_row_as_stored(
    feed_client: TestClient, headers: dict[str, str], keyed: AppConfig, db: Session
) -> None:
    """Two requests load the same user and change different settings: the
    later change must carry the earlier one's value, as the DB does."""
    user_id = _register(feed_client, headers, "Anna")
    settings = keyed.users.settings
    theme = next(t for t in settings.themes if t != settings.default_theme)
    voices = keyed.coach_voices
    voice = next(v for v in voices.ids if v != voices.default)
    factory = feed_client.app.state.session_factory  # type: ignore[attr-defined]
    with factory() as first, factory() as second:
        user_first = first.get(User, user_id)
        user_second = second.get(User, user_id)
        assert user_first is not None and user_second is not None
        users.update_settings(first, keyed, user_first, theme=theme, voice_id=None)
        users.update_settings(second, keyed, user_second, theme=None, voice_id=voice)
    last = [c for c in _changes(db) if c.entity == "users"][-1]
    payload = service.payload_of(last)
    assert payload is not None
    assert (payload["theme"], payload["voice_id"]) == (theme, voice)


def test_a_payload_holds_only_the_entitys_fields(
    feed_client: TestClient, headers: dict[str, str], keyed: AppConfig, db: Session
) -> None:
    user_id = _register(feed_client, headers, "Anna")
    auth = {**headers, "Authorization": f"Bearer {user_id}"}
    content = {"title": "Stretch", "steps": ["Reach up. 30 seconds"]}
    feed_client.post("/artifacts", json=content, headers=auth)
    entities = keyed.analytics_change_feed.entities
    rows = [c for c in _changes(db) if c.entity in entities]
    assert {c.entity for c in rows} == {"users", "artifacts"}
    for change in rows:
        payload = service.payload_of(change)
        assert payload is not None
        assert list(payload) == entities[change.entity].fields


def _with_artifact_fields(config: AppConfig, fields: list[str]) -> AppConfig:
    feed = config.analytics_change_feed
    entity = feed.entities["artifacts"].model_copy(update={"fields": fields})
    entities = {**feed.entities, "artifacts": entity}
    return config.model_copy(
        update={"analytics_change_feed": feed.model_copy(update={"entities": entities})}
    )


def _artifact_changes(db: Session) -> list[AnalyticsChange]:
    return [c for c in _changes(db) if c.entity == "artifacts"]


def test_an_edit_that_leaves_the_configured_fields_records_nothing(
    feed_client: TestClient, keyed: AppConfig, db: Session
) -> None:
    config = _with_artifact_fields(keyed, ["user_id", "created_at"])
    user = users.register(db, config, "Anna")
    content = ArtifactContent(title="Stretch", steps=["Reach up. 30 seconds"])
    saved = artifacts.create(db, config, user, content)
    assert len(_artifact_changes(db)) == 1
    edited = content.model_copy(update={"title": "Evening stretch"})
    artifacts.update(db, config, user, saved.artifact.id, edited)
    assert len(_artifact_changes(db)) == 1


def test_a_settings_change_outside_the_configured_fields_records_nothing(
    feed_client: TestClient, keyed: AppConfig, db: Session
) -> None:
    feed = keyed.analytics_change_feed
    entity = feed.entities["users"].model_copy(
        update={"fields": ["created_at", "name"]}
    )
    config = keyed.model_copy(
        update={
            "analytics_change_feed": feed.model_copy(
                update={"entities": {**feed.entities, "users": entity}}
            )
        }
    )
    user = users.register(db, config, "Anna")
    settings = config.users.settings
    theme = next(t for t in settings.themes if t != settings.default_theme)
    count = len(_changes(db))
    users.update_settings(db, config, user, theme=theme, voice_id=None)
    assert len(_changes(db)) == count


def test_a_change_to_only_a_configured_field_is_recorded(
    feed_client: TestClient, keyed: AppConfig, db: Session
) -> None:
    fields = [*keyed.analytics_change_feed.entities["artifacts"].fields]
    config = _with_artifact_fields(keyed, [*fields, "previous_versions"])
    user = users.register(db, config, "Anna")
    content = ArtifactContent(title="Stretch", steps=["Reach up. 30 seconds"])
    saved = artifacts.create(db, config, user, content)
    history = [{"origin": "manual", "task_id": None, "document": None}]

    def history_only(before: Any, versions: Any) -> Any:
        return before, [], history

    artifacts._change(db, config, user, saved.artifact.id, history_only)
    last = _artifact_changes(db)[-1]
    payload = service.payload_of(last)
    assert payload is not None and payload["previous_versions"] == history


def test_a_table_the_config_does_not_list_records_nothing(
    feed_client: TestClient, keyed: AppConfig, db: Session
) -> None:
    feed = keyed.analytics_change_feed
    entities = {n: e for n, e in feed.entities.items() if e.table != "users"}
    config = keyed.model_copy(
        update={"analytics_change_feed": feed.model_copy(update={"entities": entities})}
    )
    users.register(db, config, "Anna")
    assert _changes(db) == []


def test_an_entity_field_that_is_not_a_column_fails(keyed: AppConfig) -> None:
    feed = keyed.analytics_change_feed
    name, entity = next(iter(feed.entities.items()))
    broken = entity.model_copy(update={"fields": [*entity.fields, "no_such_column"]})
    entities = {**feed.entities, name: broken}
    config = keyed.model_copy(
        update={"analytics_change_feed": feed.model_copy(update={"entities": entities})}
    )
    with pytest.raises(ConfigError, match="no_such_column"):
        check_entities(config)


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


def test_an_agent_call_is_in_the_feed(
    feed_client: TestClient, keyed: AppConfig, db: Session
) -> None:
    result = run_agent(
        db, keyed, {"openai": FakeProvider()}, "provider_check", {"question": "Why?"}
    )
    [change] = [c for c in _changes(db) if c.entity == "agent_calls"]
    assert change.entity_id == str(result.call_id)
    payload = service.payload_of(change)
    assert payload is not None and payload["input"] == {"question": "Why?"}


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
    retention = keyed.analytics_change_feed.retention
    soon = utc_now() + timedelta(days=retention.max_age_days) - timedelta(minutes=1)
    assert service.prune(db, keyed, soon) == 0

    later = utc_now() + timedelta(days=retention.max_age_days, minutes=1)
    with caplog.at_level(logging.DEBUG):
        assert service.prune(db, keyed, later) == latest
    assert [r.levelno for r in caplog.records if "fell behind" in r.message] == [
        retention.expired_log_level.number
    ]
    assert _changes(db) == []

    answer = keyed.analytics_change_feed.answers.fell_behind
    response = feed_client.get(
        "/analytics/changes", params={"after": 0}, headers=feed_headers
    )
    assert response.status_code == answer.status
    assert response.json()["error"]["code"] == answer.code
    snapshot = feed_client.get("/analytics/snapshot", headers=feed_headers).json()
    assert snapshot["snapshot_through"] == latest
    response = feed_client.get(
        "/analytics/changes", params={"after": latest}, headers=feed_headers
    )
    assert response.status_code == 200
    assert response.json()["changes"] == []


def test_a_prune_between_the_check_and_the_page_is_caught(
    feed_client: TestClient,
    headers: dict[str, str],
    keyed: AppConfig,
    db: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A prune that commits after read() checked the position, but before it
    fetched the page, must not hand the reader a page with a gap."""
    _register(feed_client, headers, "Anna")
    factory = feed_client.app.state.session_factory  # type: ignore[attr-defined]
    later = utc_now() + timedelta(
        days=keyed.analytics_change_feed.retention.max_age_days, minutes=1
    )
    check = service._check_position

    def check_then_prune(*args: Any) -> None:
        check(*args)
        with factory() as other:
            assert service.prune(other, keyed, later) > 0

    monkeypatch.setattr(service, "_check_position", check_then_prune)
    with pytest.raises(ApiError) as error:
        service.read(db, keyed, 0, None)
    assert error.value.answer == keyed.analytics_change_feed.answers.fell_behind


def _feed_state(db: Session) -> AnalyticsFeedState:
    db.expire_all()
    return db.scalars(select(AnalyticsFeedState)).one()


def test_acknowledging_answers_the_stored_checkpoint(
    feed_client: TestClient, headers: dict[str, str], feed_headers: dict[str, str]
) -> None:
    _register(feed_client, headers, "Anna")
    path = "/analytics/changes/acknowledge"
    answers = []
    for through in (2, 1):
        response = feed_client.post(
            path, json={"through": through}, headers=feed_headers
        )
        assert response.status_code == 200, response.text
        answers.append(response.json()["acknowledged_through"])
    assert answers == [2, 2]


def test_overlapping_acknowledgements_never_lower_the_checkpoint(
    feed_client: TestClient,
    headers: dict[str, str],
    keyed: AppConfig,
    db: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A higher acknowledgement commits while a lower one is in flight: the
    lower one must not write its value over it."""
    _register(feed_client, headers, "Anna")
    _register(feed_client, headers, "Ben")
    high = _changes(db)[-1].sequence
    low = 1
    factory = feed_client.app.state.session_factory  # type: ignore[attr-defined]
    latest = service._state_and_latest
    overlapped: list[bool] = []

    def latest_then_overlap(*args: Any) -> tuple[Any, int]:
        result = latest(*args)
        if not overlapped:
            overlapped.append(True)
            with factory() as other:
                service.acknowledge(other, keyed, high)
        return result

    monkeypatch.setattr(service, "_state_and_latest", latest_then_overlap)
    service.acknowledge(db, keyed, low)
    assert _feed_state(db).acknowledged_through == high


def test_overlapping_prunes_never_lower_the_deleted_watermark(
    feed_client: TestClient,
    keyed: AppConfig,
    db: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A prune that deletes more commits while one that deletes less is in
    flight: the smaller one must not write its watermark over it."""
    max_age = timedelta(days=keyed.analytics_change_feed.retention.max_age_days)
    now = utc_now()
    for age in (max_age + timedelta(days=10), max_age + timedelta(days=5)):
        db.add(
            AnalyticsChange(
                created_at=now - age,
                entity="users",
                entity_id="1",
                operation="delete",
                payload=None,
            )
        )
    db.commit()
    older, newer = (c.sequence for c in _changes(db))
    factory = feed_client.app.state.session_factory  # type: ignore[attr-defined]
    real_delete = sa_delete
    overlapped: list[bool] = []

    def overlap_then_delete(*args: Any) -> Any:
        if not overlapped:
            overlapped.append(True)
            with factory() as other:
                # Now: both changes are past max_age.
                assert service.prune(other, keyed, now) == 2
        return real_delete(*args)

    monkeypatch.setattr(service, "delete", overlap_then_delete)
    # Seven days ago, only the older change was past max_age.
    service.prune(db, keyed, now - timedelta(days=7))
    assert _feed_state(db).deleted_through == newer > older


def test_a_prune_of_every_change_while_reading_is_not_sequence_ahead(
    feed_client: TestClient,
    headers: dict[str, str],
    keyed: AppConfig,
    db: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A prune that deletes every change while a read runs must not make the
    latest sequence look lower than the reader's valid position."""
    retention = keyed.analytics_change_feed.retention.model_copy(
        update={"acknowledged_keep_seconds": 3600}
    )
    config = keyed.model_copy(
        update={
            "analytics_change_feed": keyed.analytics_change_feed.model_copy(
                update={"retention": retention}
            )
        }
    )
    _register(feed_client, headers, "Anna")
    latest = _changes(db)[-1].sequence
    service.acknowledge(db, config, latest)
    factory = feed_client.app.state.session_factory  # type: ignore[attr-defined]
    state = service._state
    overlapped: list[bool] = []

    def state_then_prune(*args: Any) -> Any:
        result = state(*args)
        if not overlapped:
            overlapped.append(True)
            with factory() as other:
                in_an_hour = utc_now() + timedelta(seconds=3601)
                assert service.prune(other, config, in_an_hour) == latest
        return result

    monkeypatch.setattr(service, "_state", state_then_prune)
    page = service.read(db, config, latest, None)
    assert page.changes == [] and page.latest_sequence >= latest


def test_acknowledged_changes_are_kept_for_the_configured_time(
    feed_client: TestClient, headers: dict[str, str], keyed: AppConfig, db: Session
) -> None:
    retention = keyed.analytics_change_feed.retention.model_copy(
        update={"acknowledged_keep_seconds": 3600}
    )
    config = keyed.model_copy(
        update={
            "analytics_change_feed": keyed.analytics_change_feed.model_copy(
                update={"retention": retention}
            )
        }
    )
    _register(feed_client, headers, "Anna")
    latest = _changes(db)[-1].sequence
    assert service.acknowledge(db, config, latest).deleted == 0
    page = service.read(db, config, 0, None)
    assert page.changes[-1].sequence == latest

    in_an_hour = utc_now() + timedelta(seconds=3601)
    assert service.prune(db, config, in_an_hour) == latest
    with pytest.raises(ApiError) as error:
        service.read(db, config, 0, None)
    assert error.value.answer == config.analytics_change_feed.answers.fell_behind


def test_sequence_numbers_are_not_reused_after_a_prune(
    feed_client: TestClient, headers: dict[str, str], keyed: AppConfig, db: Session
) -> None:
    _register(feed_client, headers, "Anna")
    latest = _changes(db)[-1].sequence
    service.acknowledge(db, keyed, latest)
    _register(feed_client, headers, "Ben")
    assert _changes(db)[0].sequence == latest + 1


def test_telemetry_events_are_kept_only_in_the_feed_by_event_id(
    feed_client: TestClient, headers: dict[str, str], keyed: AppConfig, db: Session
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
    entity = keyed.analytics_change_feed.telemetry.entity
    changes = [c for c in _changes(db) if c.entity == entity]
    # Once per batch; analytics stores the resent one once by event_id.
    assert [(c.entity_id, c.operation) for c in changes] == [
        (event["event_id"], "telemetry_event")
    ] * 2
    payload = service.payload_of(changes[0])
    assert payload is not None
    assert payload["time_user"] == "2026-12-07T10:00:00+01:00"
    assert entity not in service.snapshot_start(db, keyed).entities

    store = feed_client.app.state.telemetry_store  # type: ignore[attr-defined]
    assert len(store.read()) == 2
    later = utc_now() + timedelta(
        days=keyed.analytics_change_feed.retention.max_age_days + 1
    )
    service.prune(db, keyed, later)
    assert store.read() == [], "pruned from the feed, the events are gone"


def test_migration_gives_waiting_events_a_level(config: AppConfig) -> None:
    events: list[dict[str, Any]] = [
        {"event": "clicked", "event_data": {}},
        {"event": "artifact_created", "event_data": None},
        {"event": "remake_finished", "event_data": {"task_status": "succeeded"}},
        {"event": "remake_finished", "event_data": {"task_status": "failed"}},
        {"event": "clicked", "event_data": {}, "level": "warning"},
    ]
    engine = make_engine(config.database.resolved_url)
    alembic = alembic_config()
    with migration_connection(engine) as connection:
        alembic.attributes["connection"] = connection
        command.upgrade(alembic, "0011")
        for event in events:
            connection.exec_driver_sql(
                "INSERT INTO analytics_changes (created_at, entity, entity_id, "
                "operation, payload) VALUES ('2026-12-02 00:00:00', "
                "'telemetry_events', 'e', 'telemetry_event', ?)",
                (json.dumps(event),),
            )
    upgrade(engine)
    with make_session_factory(engine)() as db:
        found = [service.payload_of(change) for change in _changes(db)]
    engine.dispose()
    levels = ["debug", "info", "success", "error", "warning"]
    assert found == [{**e, "level": v} for e, v in zip(events, levels, strict=True)]


def test_an_event_id_repeated_in_a_batch_keeps_the_first(
    feed_client: TestClient, headers: dict[str, str], keyed: AppConfig, db: Session
) -> None:
    event: dict[str, Any] = {
        "event_id": "0b6f1c1e-6a3e-4f5e-9d7c-2f7f6a2a4b10",
        "event": "screen_viewed",
        "client_system": {"client": "website"},
        "time_user": "2026-12-07T10:00:00+01:00",
        "session_id": "s_1",
    }
    later = {**event, "event": "screen_left"}
    response = feed_client.post(
        "/telemetry/events", json={"events": [event, later]}, headers=headers
    )
    assert response.status_code == 200, response.text
    entity = keyed.analytics_change_feed.telemetry.entity
    [change] = [c for c in _changes(db) if c.entity == entity]
    payload = service.payload_of(change)
    assert payload is not None and payload["event"] == "screen_viewed"


def test_a_rebuild_reads_the_events_below_the_snapshot_point(
    feed_client: TestClient,
    headers: dict[str, str],
    keyed: AppConfig,
    feed_headers: dict[str, str],
    db: Session,
) -> None:
    """Events have no snapshot: those still in the feed at or below
    snapshot_through must be read after deleted_through."""
    _register(feed_client, headers, "Anna")
    snapshot = feed_client.get("/analytics/snapshot", headers=feed_headers).json()
    through, deleted = snapshot["snapshot_through"], snapshot["deleted_through"]
    assert deleted <= through
    response = feed_client.get(
        "/analytics/changes",
        params={
            "after": deleted,
            "limit": keyed.analytics_change_feed.page.max_size,
        },
        headers=feed_headers,
    )
    entity = keyed.analytics_change_feed.telemetry.entity
    events = [
        c
        for c in response.json()["changes"]
        if c["entity"] == entity and c["sequence"] <= through
    ]
    assert [c["payload"]["event"] for c in events] == ["user_registered"]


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
        state = db.scalars(select(AnalyticsFeedState)).one()
        assert state.deleted_through == 1
        with pytest.raises(ApiError) as error:
            service.read(db, config, 0, None)
        assert error.value.answer == config.analytics_change_feed.answers.fell_behind
        assert service.snapshot_start(db, config).snapshot_through == 1
        users.register(db, config, "Ben")
        assert [c.sequence for c in service.read(db, config, 1, None).changes] == [2]
    engine.dispose()


def test_a_snapshot_of_one_user_pages_over_only_their_rows(
    feed_client: TestClient, feed_headers: dict[str, str], headers: dict[str, str]
) -> None:
    anna = _register(feed_client, headers, "Anna")
    ben = _register(feed_client, headers, "Ben")
    # Interleaved, so a page limited before the filter would come out short.
    texts: dict[int, list[str]] = {anna: [], ben: []}
    for number in range(3):
        for user_id in (ben, anna):
            text = f"user {user_id} entry {number}"
            auth = {**headers, "Authorization": f"Bearer {user_id}"}
            response = feed_client.post(
                "/session-log", json={"text": text}, headers=auth
            )
            assert response.status_code == 201, response.text
            texts[user_id].append(text)

    def page(user_id: int, after_id: int = 0) -> dict[str, Any]:
        response = feed_client.get(
            "/analytics/snapshot/session_logs",
            params={"user_id": user_id, "after_id": after_id, "limit": 2},
            headers=feed_headers,
        )
        assert response.status_code == 200, response.text
        body: dict[str, Any] = response.json()
        return body

    first = page(anna)
    assert [r["payload"]["text"] for r in first["rows"]] == texts[anna][:2]
    assert first["has_more"]
    second = page(anna, first["next_after_id"])
    assert [r["payload"]["text"] for r in second["rows"]] == texts[anna][2:]
    assert not second["has_more"]

    auth = {**headers, "Authorization": f"Bearer {anna}"}
    assert feed_client.delete("/users/me", headers=auth).status_code == 204
    gone = page(anna)
    assert gone["rows"] == [] and not gone["has_more"]
    assert len(page(ben)["rows"]) == 2


def test_a_snapshot_by_user_needs_user_id_in_the_entitys_fields(
    feed_client: TestClient, keyed: AppConfig, db: Session
) -> None:
    config = _with_artifact_fields(keyed, ["created_at"])
    with pytest.raises(ApiError) as error:
        service.snapshot_page(db, config, "artifacts", 0, None, user_id=1)
    answers = config.analytics_change_feed.answers
    assert error.value.answer == answers.entity_has_no_user
