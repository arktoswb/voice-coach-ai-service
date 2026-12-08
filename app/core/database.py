"""DB setup: the engine, request sessions, and migrations.

create_app() makes the engine from the database config. It does not connect:
the app runs the migrations up to the latest at startup, which also creates the
SQLite file on first run. DB models live in app/models/ and derive from Base.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config as AlembicConfig
from sqlalchemy import Connection, DateTime, Engine, create_engine, event
from sqlalchemy.engine import Dialect, make_url
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from sqlalchemy.types import TypeDecorator

from app.core.config import REPO_ROOT

MIGRATIONS_DIR = REPO_ROOT / "migrations"


class Base(DeclarativeBase):
    pass


class UTCDateTime(TypeDecorator[datetime]):
    """A UTC datetime that is timezone-aware when read back. SQLite does not
    keep the offset, so values are stored as naive UTC."""

    impl = DateTime
    cache_ok = True

    def process_bind_param(
        self, value: datetime | None, dialect: Dialect
    ) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("UTCDateTime needs a timezone-aware datetime")
        return value.astimezone(UTC).replace(tzinfo=None)

    def process_result_value(
        self, value: datetime | None, dialect: Dialect
    ) -> datetime | None:
        return None if value is None else value.replace(tzinfo=UTC)


def utc_now() -> datetime:
    return datetime.now(UTC)


def _is_sqlite(engine: Engine | Connection) -> bool:
    return engine.dialect.name == "sqlite"


def make_engine(url: str) -> Engine:
    connect_args: dict[str, Any] = {}
    sqlite = make_url(url).get_backend_name() == "sqlite"
    if sqlite:
        # Requests run in a thread pool; each uses its own session.
        connect_args["check_same_thread"] = False
    engine = create_engine(url, connect_args=connect_args)
    if sqlite:
        # SQLite checks foreign keys, and runs ON DELETE CASCADE, only when
        # each connection turns them on.
        @event.listens_for(engine, "connect")
        def _foreign_keys_on(dbapi_connection: Any, _: Any) -> None:
            dbapi_connection.execute("PRAGMA foreign_keys = ON")

    return engine


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, expire_on_commit=False)


def alembic_config() -> AlembicConfig:
    config = AlembicConfig()
    config.set_main_option("script_location", str(MIGRATIONS_DIR))
    return config


@contextmanager
def migration_connection(engine: Engine) -> Iterator[Connection]:
    """A connection in a transaction, for running migrations.

    On SQLite, foreign keys are off while migrations run and checked after.
    A migration there changes a table by copying it and dropping the old one,
    and with foreign keys on, that drop would delete the rows that point to it.
    Creates the SQLite file's folder."""
    url = engine.url
    sqlite = _is_sqlite(engine)
    if sqlite and url.database not in (None, ":memory:"):
        Path(url.database).parent.mkdir(parents=True, exist_ok=True)
    with engine.connect() as connection:
        if sqlite:
            # Has no effect inside a transaction, so it runs before one.
            connection.exec_driver_sql("PRAGMA foreign_keys = OFF")
            connection.commit()
        try:
            with connection.begin():
                yield connection
                if sqlite:
                    broken = connection.exec_driver_sql(
                        "PRAGMA foreign_key_check"
                    ).all()
                    if broken:
                        raise RuntimeError(
                            f"Migration left rows with broken foreign keys: {broken}"
                        )
        finally:
            if sqlite:
                connection.exec_driver_sql("PRAGMA foreign_keys = ON")
                connection.commit()


def upgrade(engine: Engine) -> None:
    """Run the migrations up to the latest."""
    config = alembic_config()
    with migration_connection(engine) as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, "head")
