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

## Agents: routes by effort, A/B tests by config

- An agent declares an effort (low, medium, high) in its config, and `configs/providers/routes.json` names the route for each. A route is picked by name: changing a model is a config edit, and an experiment shows whether it was better.
- Every route spells out the settings sent with each call: reasoning effort, output token limit and temperature, null when the model does not take one. No provider default applies unseen, and each logged call copies the route's model and settings, so the log stays true after the config changes.
- An experiment variant changes the route, the prompt, or both. A call made for a user always gets the same variant, from a hash of the experiment id and user id, so a user does not switch variants between calls.
- Calls are synchronous and not streamed. Endpoints that run agents start a task the client polls.
- One `agent_calls` row is written per call when it ends, whatever the outcome, with the raw answer even when it does not fit the schema. A crash mid-call leaves no row.
- The provider returns text and the core validates it, so tests with a fake provider check the same path as real calls.
