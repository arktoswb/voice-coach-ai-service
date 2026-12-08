# Decisions

## Local DB: SQLite file

The service uses a SQLite file at `data/voice_coach.db` (`configs/system/database.json`), not Postgres in docker-compose.

- The service runs on one local PC for one person's use. SQLite handles that load.
- Analytics keeps its own DB and reads this service through the HTTP change feed, so no second process needs this DB.
- Install stays one command, with no Docker.
- The DB layer goes through SQLAlchemy, so moving to Postgres is a change of URL plus a driver.

## Tooling: uv

`uv sync` installs, `uv run serve` runs, the same on macOS, Linux and Windows. uv also installs the Python version in `.python-version`. Spellcheck is codespell so the repo needs no Node.

## Login: a bearer token with no server state

A user is only a name. Registering or logging in answers with a token, which the client sends as `Authorization: Bearer <token>`. The token is the user's id, and the service keeps no login state.

- The service runs on one local PC with no passwords, so anyone may log in as any user. A token cannot protect anything here.
- The bearer token shape is what carries over to a project with real auth. Such projects check a signed token on each request, from a hosted provider or their own JWT, and usually keep no sessions table. Only `token_for()` and `user_for_token()` in `app/services/users/service.py` change; clients and the other endpoints stay the same.
- Logout only records the event. The token keeps working, as a signed token without a revocation list would.

## Migrations: Alembic, run at startup

The app migrates the DB to the latest schema when it starts, so a new install and an update both need only `uv run serve`. The Alembic command line reads its settings from `pyproject.toml` and the DB URL from the database config.
