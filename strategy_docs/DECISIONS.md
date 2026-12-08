# Decisions

## Local DB: SQLite file

The service uses a SQLite file at `data/voice_coach.db` (`configs/system/database.json`), not Postgres in docker-compose.

- The service runs on one local PC for one person's use. SQLite handles that load.
- Analytics keeps its own DB and reads this service through the HTTP change feed, so no second process needs this DB.
- Install stays one command, with no Docker.
- The DB layer goes through SQLAlchemy, so moving to Postgres is a change of URL plus a driver.

## Tooling: uv

`uv sync` installs, `uv run serve` runs, the same on macOS, Linux and Windows. uv also installs the Python version in `.python-version`. Spellcheck is codespell so the repo needs no Node.

## Login: a name and a token in the DB

A user is only a name. Logging in opens a row in `login_sessions` and returns its random token, which the client sends as a bearer token.

- The service runs on one local PC, so anyone at it may log in as any user. A password would protect nothing.
- A token stored in the DB, unlike a signed token, stops working at logout and needs no secret key.
- Tokens do not expire. Adding an expiry is a column and a check.

## Migrations: Alembic, run at startup

The app migrates the DB to the latest schema when it starts, so a new install and an update both need only `uv run serve`. The Alembic command line reads its settings from `pyproject.toml` and the DB URL from the database config.
