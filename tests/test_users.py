from typing import Any

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from app.core.config import AppConfig, MediaKind
from app.core.database import (
    Base,
    alembic_config,
    make_engine,
    make_session_factory,
    migration_connection,
    upgrade,
)
from app.core.errors import ApiError
from app.models import (
    AnalyticsChange,
    SessionLog,
    User,
)
from app.services.agents.core import run_agent
from app.services.media.store import add_media
from app.services.telemetry.store import TelemetryStore
from app.services.users import service
from tests.fakes import FakeProvider, image_bytes


def _register(client: TestClient, headers: dict[str, str], name: str) -> Any:
    response = client.post("/users", json={"name": name}, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


def _auth(headers: dict[str, str], token: str) -> dict[str, str]:
    return {**headers, "Authorization": f"Bearer {token}"}


def _events(store: TelemetryStore) -> list[tuple[str, str | None]]:
    return [(r.event, r.user_id) for r in store.read()]


def test_migrations_match_models(engine: Engine) -> None:
    """Tables, columns, indexes and foreign keys, as autogenerate sees them."""
    with engine.connect() as connection:
        context = MigrationContext.configure(connection)
        assert compare_metadata(context, Base.metadata) == []


@pytest.fixture
def engine(config: AppConfig) -> Engine:
    engine = make_engine(config.database.resolved_url)
    upgrade(engine)
    return engine


def test_foreign_keys_are_on_after_migrations(engine: Engine) -> None:
    with engine.connect() as connection:
        assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1


def test_register_gives_defaults_and_logs_in(
    client: TestClient,
    headers: dict[str, str],
    config: AppConfig,
    telemetry_store: TelemetryStore,
) -> None:
    body = _register(client, headers, "  Anna ")
    user = body["user"]
    assert user["name"] == "Anna"
    assert user["settings"] == {
        "theme": config.users.settings.default_theme,
        "voice_id": config.coach_voices.default,
    }
    assert user["created_at"].endswith("Z") or "+00:00" in user["created_at"]
    assert body["token"]
    [record] = telemetry_store.read()
    assert (record.event, record.user_id) == ("user_registered", str(user["id"]))
    assert record.session_id == "s_1"
    assert record.client_version == "9.9.9"


@pytest.mark.parametrize("name", ["", "   ", "x" * 41])
def test_register_rejects_bad_name(
    client: TestClient, headers: dict[str, str], name: str
) -> None:
    response = client.post("/users", json={"name": name}, headers=headers)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "user_name_invalid"


def test_register_rejects_taken_name_ignoring_case(
    client: TestClient, headers: dict[str, str]
) -> None:
    _register(client, headers, "Ödön")
    response = client.post("/users", json={"name": "öDÖN"}, headers=headers)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "user_name_taken"


def test_list_users_oldest_first(client: TestClient, headers: dict[str, str]) -> None:
    assert client.get("/users", headers=headers).json() == {"users": []}
    first = _register(client, headers, "Bea")["user"]
    second = _register(client, headers, "Al")["user"]
    users = client.get("/users", headers=headers).json()["users"]
    assert [u["id"] for u in users] == [first["id"], second["id"]]
    assert set(users[0]) == {"id", "name", "created_at"}


def test_login_and_logout(
    client: TestClient, headers: dict[str, str], telemetry_store: TelemetryStore
) -> None:
    user_id = _register(client, headers, "Anna")["user"]["id"]
    response = client.post("/auth/login", json={"user_id": user_id}, headers=headers)
    assert response.status_code == 200
    token = response.json()["token"]
    assert response.json()["user"]["id"] == user_id

    settings = client.get("/users/me/settings", headers=_auth(headers, token))
    assert settings.status_code == 200

    response = client.post("/auth/logout", headers=_auth(headers, token))
    assert response.status_code == 204

    uid = str(user_id)
    assert _events(telemetry_store) == [
        ("user_registered", uid),
        ("user_logged_in", uid),
        ("user_logged_out", uid),
    ]


def test_login_unknown_user(client: TestClient, headers: dict[str, str]) -> None:
    response = client.post("/auth/login", json={"user_id": 999}, headers=headers)
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "user_not_found"


# No token, not a token, a user that does not exist, a number too big for the DB.
@pytest.mark.parametrize("token", [None, "wrong", "999", "9" * 30])
def test_endpoints_need_login(
    client: TestClient, headers: dict[str, str], token: str | None
) -> None:
    sent = _auth(headers, token) if token else headers
    for response in [
        client.get("/users/me/settings", headers=sent),
        client.patch("/users/me/settings", json={}, headers=sent),
        client.post("/auth/logout", headers=sent),
        client.delete("/users/me", headers=sent),
    ]:
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "not_logged_in"


def test_update_settings(
    client: TestClient,
    headers: dict[str, str],
    config: AppConfig,
    telemetry_store: TelemetryStore,
) -> None:
    body = _register(client, headers, "Anna")
    auth = _auth(headers, body["token"])
    before = body["user"]["settings"]
    theme = config.users.settings.themes[-1]
    voice = config.coach_voices.ids[-1]

    response = client.patch("/users/me/settings", json={"theme": theme}, headers=auth)
    assert response.json() == {"theme": theme, "voice_id": before["voice_id"]}
    response = client.patch(
        "/users/me/settings", json={"voice_id": voice}, headers=auth
    )
    assert response.json() == {"theme": theme, "voice_id": voice}
    assert client.get("/users/me/settings", headers=auth).json() == response.json()

    # Saving the same values changes nothing and emits nothing.
    client.patch("/users/me/settings", json={"theme": theme}, headers=auth)
    changes = [r for r in telemetry_store.read() if r.event == "settings_changed"]
    assert [r.event_data for r in changes] == [
        {
            "theme_before": before["theme"],
            "theme_after": theme,
            "voice_id_before": before["voice_id"],
            "voice_id_after": before["voice_id"],
        },
        {
            "theme_before": theme,
            "theme_after": theme,
            "voice_id_before": before["voice_id"],
            "voice_id_after": voice,
        },
    ]


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"theme": "pink"}, "theme_unknown"),
        ({"voice_id": "nobody"}, "voice_unknown"),
    ],
)
def test_update_settings_rejects_unknown_values(
    client: TestClient, headers: dict[str, str], change: dict[str, str], code: str
) -> None:
    auth = _auth(headers, _register(client, headers, "Anna")["token"])
    response = client.patch("/users/me/settings", json=change, headers=auth)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == code
    assert response.json()["error"]["accepted"]


# Deleting


@pytest.fixture
def db(client: TestClient) -> Any:
    with client.app.state.session_factory() as session:  # type: ignore[attr-defined]
        yield session


def _fill(
    client: TestClient, auth: dict[str, str], user_id: int, db: Session, config: Any
) -> None:
    """One row of every kind a user can have."""
    for path, body in [
        ("/artifacts", {"title": "Yoga", "steps": ["Mountain pose. 1 minute"]}),
        ("/session-log", {"text": "A walk"}),
        ("/feature-requests", {"message": "More yoga"}),
        ("/contact-messages", {"message": "Hello"}),
    ]:
        response = client.post(path, json=body, headers=auth)
        assert response.status_code == 201, response.text
    add_media(db, image_bytes(MediaKind.IMAGE), MediaKind.IMAGE, user_id)
    run_agent(
        db,
        config,
        {"openai": FakeProvider()},
        "provider_check",
        {"question": "Why?"},
        user_id=user_id,
    )


def test_delete_user(
    client: TestClient,
    headers: dict[str, str],
    config: AppConfig,
    telemetry_store: TelemetryStore,
    db: Session,
) -> None:
    anna, ben = (_register(client, headers, name) for name in ("Anna", "Ben"))
    anna_id, ben_id = anna["user"]["id"], ben["user"]["id"]
    auth = _auth(headers, anna["token"])
    _fill(client, auth, anna_id, db, config)
    _fill(client, _auth(headers, ben["token"]), ben_id, db, config)
    last = db.scalars(
        select(AnalyticsChange.sequence).order_by(AnalyticsChange.sequence.desc())
    ).first()

    response = client.delete("/users/me", headers=auth)
    assert response.status_code == 204
    assert response.content == b""

    db.expire_all()
    users = client.get("/users", headers=headers).json()["users"]
    assert [u["id"] for u in users] == [ben_id]
    for deleted in service.DELETED_WITH_USER:
        assert db.scalars(select(deleted.user_id)).all() == [ben_id]
    for kept in service.KEPT_WITHOUT_USER:
        assert db.scalars(select(kept.user_id).order_by(kept.id)).all() == [
            None,
            ben_id,
        ]
    assert _events(telemetry_store)[-1] == ("user_deleted", str(anna_id))

    # Analytics hears of every row the delete touched, and of no other.
    telemetry = config.analytics_change_feed.telemetry.entity
    changes = db.scalars(
        select(AnalyticsChange).where(
            AnalyticsChange.sequence > last, AnalyticsChange.entity != telemetry
        )
    ).all()
    feed = config.analytics_change_feed
    expected = {
        (feed.entity_of_table(model.__tablename__), operation)
        for models, operation in [
            ((*service.DELETED_WITH_USER, User), "delete"),
            (service.KEPT_WITHOUT_USER, "upsert"),
        ]
        for model in models
        if feed.entity_of_table(model.__tablename__) is not None
    }
    assert {(c.entity, c.operation) for c in changes} == expected
    assert len(changes) == len(expected)


def test_a_deleted_users_token_and_id_are_never_used_again(
    client: TestClient, headers: dict[str, str]
) -> None:
    first = _register(client, headers, "Anna")
    auth = _auth(headers, first["token"])
    assert client.delete("/users/me", headers=auth).status_code == 204
    second = _register(client, headers, "Anna")
    assert second["user"]["id"] != first["user"]["id"]
    for response in [
        client.get("/users/me/settings", headers=auth),
        client.delete("/users/me", headers=auth),
    ]:
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "not_logged_in"


def test_overlapping_deletes_delete_once(
    client: TestClient, headers: dict[str, str], config: AppConfig, db: Session
) -> None:
    body = _register(client, headers, "Anna")
    user = db.get_one(User, body["user"]["id"])
    client.delete("/users/me", headers=_auth(headers, body["token"]))
    with pytest.raises(ApiError) as raised:
        service.delete(db, config, user)
    assert raised.value.answer == config.users.answers.not_logged_in
    deletes = select(AnalyticsChange).where(AnalyticsChange.operation == "delete")
    assert len(db.scalars(deletes).all()) == 1


def test_delete_covers_every_table_that_names_a_user() -> None:
    """A new table with a foreign key to users needs a place in the service,
    so that its changes reach analytics."""
    rules = {
        table.name: key.ondelete
        for table in Base.metadata.tables.values()
        for key in table.foreign_keys
        if key.column.table.name == User.__tablename__
    }
    assert rules == {
        **{m.__tablename__: "CASCADE" for m in service.DELETED_WITH_USER},
        **{m.__tablename__: "SET NULL" for m in service.KEPT_WITHOUT_USER},
    }


def test_the_user_ids_migration_keeps_users_and_their_rows(config: AppConfig) -> None:
    engine = make_engine(config.database.resolved_url)
    alembic = alembic_config()
    with migration_connection(engine) as connection:
        alembic.attributes["connection"] = connection
        command.upgrade(alembic, "0009")
        connection.exec_driver_sql(
            "INSERT INTO users (id, name, name_key, created_at, theme, voice_id) "
            "VALUES (4, 'Anna', 'anna', '2026-12-01 00:00:00', 'black', 'v')"
        )
        connection.exec_driver_sql(
            "INSERT INTO session_logs (id, user_id, created_at, updated_at, text) "
            "VALUES (1, 4, '2026-12-02 00:00:00', '2026-12-02 00:00:00', 'A walk')"
        )
    upgrade(engine)
    with make_session_factory(engine)() as db:
        assert db.get_one(SessionLog, 1).user_id == 4
        service.delete(db, config, db.get_one(User, 4))
        assert db.scalars(select(SessionLog)).all() == []
        assert service.register(db, config, "Anna").id == 5
        with pytest.raises(ApiError):
            service.register(db, config, "ANNA")
    engine.dispose()
