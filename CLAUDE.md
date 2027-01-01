# CLAUDE.md

Guidance for Claude Code sessions in this repo.

## Session routine

Start:

1. Read `REPO_ARCHITECTURE.md`.
2. Read `configs/versions.json`.

End:

1. Add what changed to the version in development in `configs/versions.json`, first adding the next version in development when the last one is released: `changes`, and `compatibility` if it changes. One short line per change; details belong in docs. Shorten or merge the version's other entries when that keeps the list small. Never edit a released version's entry.
2. Update every file in `integration_docs/` the change touches (endpoints, schemas, telemetry).
3. Run all checks (below) and make them pass.

## Commands

```bash
uv sync                      # install (also the dev tools)
uv run serve                 # run at http://127.0.0.1:8000, reloads on change
uv run telemetry-doc         # regenerate integration_docs/TELEMETRY.md from configs/telemetry/
uv run python scripts/call_agent/call_agent.py --list   # agents; run one: NAME '{json}'
uv run python web_tools/call_agent/server.py            # the same from a page, at http://127.0.0.1:8001
uv run python scripts/integration_tests/artifacts.py    # end-to-end checks against a running service
uv run python scripts/integration_tests/artifact_tasks.py   # the same for AI create and remake; calls the real provider
uv run python scripts/integration_tests/step_media.py       # the same for images and videos of steps; calls the real providers
uv run python scripts/integration_tests/session_log.py      # the same for the Session Log; also feedback.py
uv run python scripts/integration_tests/speech.py           # the same for voices and text to speech; calls Google
uv run python scripts/integration_tests/analytics_change_feed.py   # the same for the analytics change feed; needs ANALYTICS_API_KEY

# All CI checks
uv run codespell && uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run pytest

uv run ruff check . --fix    # fix lint
uv run ruff format .         # format
uv run pytest tests/test_health.py::test_health -v   # one test
```

## Rules

- Business logic lives in `configs/`. Code is boilerplate that implements configs. No loose constants in code: a value that could change goes in a config.
- Tests never pin config values, so configs can change without touching tests. A test reads what it expects from the loaded config, or sets up the config it needs in its own copy, as `TEST_EXPERIMENTS` in `tests/conftest.py` does. Config contents are checked by their typed models at startup, not by tests.
- Code reads configs, `.env` and the environment only through `app/core/config.py`. Routers get the loaded config with the `ConfigDep` dependency from `app/core/deps.py`. A test fails if other code reads them directly.
- A new config file needs a typed model and an entry in `CONFIG_FILES` in `app/core/config.py`, or a place in a folder registered there, such as `configs/telemetry/`. Startup fails on a JSON file under `configs/` without one.
- A new secret goes in three places: `configs/secrets.json`, the `Secrets` model, and `.env.example`. Tests check they agree. Read a secret with `config.secrets.require(name)`.
- Server telemetry events are only those in `configs/telemetry/server_events.json`. A server event is added there, with its own data fields, together with the code that emits it, then `uv run telemetry-doc`. Client screens and events belong to each client's own config; the service checks only their format. Server code emits with `emit()` from `app/services/telemetry/store.py`.
- Analytics data is the entities and fields in `configs/system/analytics_change_feed.json`. Code that writes one of those entities calls `record_upsert()` or `record_delete()` from `app/services/analytics_change_feed/recorder.py` before it commits, so the change goes in the same transaction. An update passes the payload from before the write, from `analytics_payload()`, and is recorded only when the configured fields changed. A delete the DB cascades records each cascaded entity's delete too.
- A new agent is a file in `app/services/agents/` with its input and output models, an entry in `registry.py`, a config of the same name in `configs/agents/`, and an input in `scripts/call_agent/examples/`. A prompt longer than a line goes in `configs/agents/<agent>.system.md` or `<agent>.user.md`, named in the config as `{"$file": "..."}`. Text that agents share goes in its own file, which each names in a list: `{"$file": ["<agent>.system.md", "<shared>.system.md"]}`. It calls providers only through `run_agent()`, which logs every call.
- Every API call carries `X-API-Version`, the API version the client was built against, checked against `configs/versions.json`, and `X-Client-Version`, the client's own version, only recorded. Released versions stay compatible: a change that would break a released client needs a new endpoint or a version-aware answer, not an edit.
- No names, logos, texts, bundle ids or namespaces of the source product anywhere. Do not mention source features that were left out.
- Port code from the source repos by reading it and rewriting it into this architecture. Never copy a file and trim it.
- In docs and comments, use plain text and lists. No unicode or ASCII art, box-drawing characters or arrows.
