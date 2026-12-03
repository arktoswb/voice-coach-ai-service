# Decisions

## Local DB: SQLite file

The service uses a SQLite file at `data/voice_coach.db` (`configs/system/database.json`), not Postgres in docker-compose.

- The service runs on one local PC for one person's use. SQLite handles that load.
- Analytics keeps its own DB and reads this service through the HTTP change feed, so no second process needs this DB.
- Install stays one command, with no Docker.
- The DB layer goes through SQLAlchemy, so moving to Postgres is a change of URL plus a driver.

## Tooling: uv

`uv sync` installs, `uv run serve` runs, the same on macOS, Linux and Windows. uv also installs the Python version in `.python-version`. Spellcheck is codespell so the repo needs no Node.
