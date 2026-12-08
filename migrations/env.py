"""Alembic environment.

The app runs the migrations at startup and passes its connection in
config.attributes. The alembic command line, for example to write a new
migration with `uv run alembic revision --autogenerate -m "..."`, connects to
the DB from the database config instead.
"""

from alembic import context
from sqlalchemy import Connection

import app.models  # noqa: F401  registers every table on Base.metadata
from app.core.config import load_config
from app.core.database import Base, make_engine, migration_connection


def _run(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=Base.metadata,
        # SQLite changes a table by copying it; batch mode writes that for us.
        render_as_batch=True,
    )
    with context.begin_transaction():
        context.run_migrations()


given = context.config.attributes.get("connection")
if given is not None:
    _run(given)
else:
    engine = make_engine(load_config().database.resolved_url)
    with migration_connection(engine) as connection:
        _run(connection)
