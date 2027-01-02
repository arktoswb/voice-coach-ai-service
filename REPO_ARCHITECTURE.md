# REPO_ARCHITECTURE.md

Where files go in this repo, including folders that do not exist yet. Do not create empty folders. When a new file needs a home, find it here.

`CLAUDE.md` tells each session: read this file first, then `configs/versions.json`.

This repo is the DB and API service. It has no frontend: the website and the analytics service are separate repos that call it.

## Layout

- `README.md`. Concise. What is included, what is not, how the repo can be useful.
- `LICENSE`. MIT.
- `.github/workflows/ci.yml`. Spellcheck, lint, format, type check, tests.
- `CLAUDE.md`. Commands, session start and end routine, rules.
- `REPO_ARCHITECTURE.md`. This file.
- `pyproject.toml`, `uv.lock`, `.python-version`. Dependencies and tool settings (ruff, mypy, pytest, codespell, alembic).
- `.env.example`. Every secret named in `configs/secrets.json`, empty. The real `.env` is never committed.
- `configs/`. JSON files that configure the project. All business logic lives here. No loose constants in code. A new feature that can use a config gets one. Every file has a typed model in `app/core/config.py`, which is the only code that reads them. Text too long to read in JSON, such as a prompt, goes in its own file next to the JSON, which names it as `{"$file": "name.md"}`, or as a list of names to join, so configs can share text: `{"$file": ["name.md", "shared.md"]}`. Startup fails on a missing file and on a file no config names.
  - `versions.json`. Log of released versions and the version in development, with a description of changes and backwards compatibility rules for each. Released versions stay compatible. Unreleased features need no compatibility. The client passes its version in every API call, and the service answers by the rules at the top of this file.
  - `secrets.json`. Describes each secret. Values live in `.env`.
  - `system/`. Server, DB, API, session, etc.
    - `server.json`. Host, port, log format, CORS.
    - `database.json`. DB URL. A SQLite file in `data/`.
    - `api.json`. Version check headers, exempt paths and the answers to clients that fail it.
    - `web_tools.json`. Host and port of the local pages in `web_tools/`.
    - `analytics_change_feed.json`. The change feed analytics reads: the analytics entities and their fields, the key header and secret, page sizes, retention of changes, error answers.
  - `telemetry/`. The telemetry format, the levels of events with their colors, and the server's events, read as one config. Clients keep their own screens and events in their own repos. `integration_docs/TELEMETRY.md` is generated from it.
    - `contract.json`. Rules, emitters, envelope, request headers, the format of client events, ingest limits. Accepted events are stored in the DB.
    - `client_system.json`. Optional fields describing the client's device, OS and browser.
    - `server_events.json`. The closed list of server events, each with its own `event_data` fields. An event is added with the server code that emits it.
  - `providers/`
    - `routes.json`. OpenAI models by effort: low, medium, high, and image routes for agents that draw: images by OpenAI, videos by the Gemini API. Placeholders for other providers. No scores, no costs.
    - `experiments.json`. A/B agent tests.
  - `agents/`. One config per agent. System prompt, settings, input construction rules, etc. A long prompt is a file next to it: `<agent>.system.md`, `<agent>.user.md`.
  - `services/`. Service-related configs. Most business logic is implemented by services.
    - `users.json`. Name rules, themes and the default theme, error answers.
    - `artifacts.json`. Artifact document schema version, how many changes can be undone, limits, repair defaults, error answers.
    - `session_log.json`. The longest Session Log text, error answers.
    - `feedback.json`. Feature request and contact message limits, error answers.
    - `speech.json`. Text to speech: the longest text, how Google is called, the audio cache, error answers.
    - `artifact_tasks.json`. Tasks that create or remake an artifact with an agent: the longest user request (the box text, not the system prompt), how many artifacts the agent reads, parallel tasks, how long finished tasks are kept, how clients poll (sent to them in each task), log levels, error answers.
    - `step_media.json`. Images and videos of steps: which reference images are offered, tasks and polling, how long unused images are kept, error answers.
  - `content/`. Example prompts for the use cases, placeholder suggestions, coach voices, etc. No default artifacts.
    - `coach_voices.json`. The coach voices a user can pick, with display names, and the default.
    - `example_prompts.json`. Example prompts for the create box, one per use case.
    - `reference_images.json`. The default reference images agents draw steps from: a female and a male character per theme.
- `assets/`. Files the service serves that are not configs.
  - `reference_images/`. The images named in `configs/content/reference_images.json`, drawn with `scripts/create_content/reference_images.py`.
- `integration_docs/`. Docs shared between repos. Owned by this service. Updated with every change that touches them.
  - `API_USER.md`. Endpoints for clients, with input and output examples.
  - `API_ANALYTICS.md`. Change-feed endpoints for analytics.
  - `COACH_ARTIFACT_SCHEMA.md`. The artifact document, what clients send, the repairs, examples.
  - `TELEMETRY.md`. An intro kept in the file, and a part generated from `configs/telemetry/` with `uv run telemetry-doc`. A test fails when they disagree.
- `strategy_docs/`. Strategy, decisions and implementation plans.
  - `website_telemetry_draft.json`. A first list of the website's screens and events, for the website repo to move into its own config.
- `scripts/`
  - `integration_tests/`. End-to-end checks against a running service, one script per domain. The tests run each against the app in memory too.
  - `user_data_migration/`. Update all users' data instead of keeping old formats readable. This includes stored telemetry events when the catalog in `configs/telemetry/` changes. The analytics repo needs a matching script for its copy. `telemetry_file_to_db.py` moves events from the old JSON Lines file into the DB. `export_event_details.py` writes what the server events of 0.2.0 tell and older ones left out, for the analytics repo's `update_server_events.py`.
  - `reports/`
  - `create_content/`. Make content the service ships with. `reference_images.py` draws default reference images with AI, from the prompts in `reference_images.json` next to it, into `data/` to look at first.
  - `call_agent/`. Run any agent by name. `examples/` holds one input per agent. An input can leave out fields the agent's spec gives defaults for: the artifact agents fill `context_artifacts` with none and `rules` from config.
- `web_tools/`. Small web pages for tasks where console output is not enough, such as running scripts. Each runs its own small server, apart from the service, on the host and port in `configs/system/web_tools.json`.
  - `call_agent/`. Pick an agent, give its input, an experiment and a provider key, and read the logged control call and variant calls. For an agent that draws, pick the reference image and see the drawing. The input can start from an example: the agent's file in `scripts/call_agent/examples/`, or that input with a create box example prompt from `configs/content/example_prompts.json`, or for a remake one of the artifact's remake placeholders. For the artifact agents, the user context is set apart from the input: none, a user's artifacts read from the DB as an artifact task reads them (the call can then be logged for that user), or a JSON list; the rules come from config unless overridden.
- `danger_zone/`
  - `DB_SQL_GUIDE.md`
  - `CURL_GUIDE.md`
- `data/`. Local SQLite DB file. Gitignored, created on first run.
- `app/`. Source code: boilerplate that implements the configs.
  - `main.py`. `create_app()` and the `serve` entry point.
  - `core/`. Config loader (`config.py`), API version check (`versioning.py`), shared dependencies (`deps.py`), answers to Range requests (`ranges.py`), error answers (`errors.py`), DB setup and migration runner (`database.py`).
  - `routers/`. Endpoints, one file per domain. Thin: parse, call a service, answer.
    - `schemas.py`. Request and response models shared by several routers. A model used by one router stays in its file.
  - `services/`. Business logic, one folder per domain, driven by `configs/services/` and `configs/agents/`.
    - `telemetry/`. Event check, the store that puts accepted events in the change feed, `emit()` for server events, and the doc generator.
    - `analytics_change_feed/`. Recording a change when a service writes an analytics entity (`recorder.py`), reading, acknowledging and pruning changes, and the snapshot (`service.py`), and the timer that prunes (`pruner.py`).
    - `users/`. Register, log in and out, settings, delete.
    - `artifacts/`. The artifact document, its repair and the strict form agents read and write (`document.py`), the user's artifacts and undoing their changes (`service.py`), what a change did, for telemetry (`changes.py`), and the telemetry of saved artifacts (`events.py`), and the in-memory tasks that create or remake one with an agent (`tasks.py`).
    - `media/`. Images and videos agents drew, kept in the DB, and reading reference images (`store.py`). Cutting the clip out of its video (`video.py`).
    - `step_media/`. The reference images offered for a step (`references.py`) and the in-memory tasks that draw a step with an agent (`tasks.py`).
    - `records/`. Services that are little more than reads and writes of their tables, one file each: the Session Log, entries of free text (`session_log.py`), feature requests and contact messages (`feedback.py`). A service that grows its own logic moves to a folder of its own.
    - `speech/`. Text to speech: the Google call (`google.py`), the audio cache (`cache.py`), and the service that checks requests and uses both (`service.py`).
    - `agents/`. The agent core (`core.py`), providers (`providers.py`, and `gemini.py` for videos), the registry (`registry.py`), agent calls made by hand from scripts and web tools (`manual_calls.py`) and one file per agent with its input and output models. An agent's file and its config in `configs/agents/` share its name.
  - `models/`. DB models, one file per domain. `__init__.py` imports them all, so the migrations see every table. `analytics_change.py` holds the analytics change feed's tables.
- `migrations/`. Alembic migrations, starting from one clean initial migration in `versions/`. The app runs them to the latest at startup. Write a new one with `uv run alembic revision --autogenerate -m "..."`, then read and tidy it.
- `tests/`. Unit and API tests (pytest), mirroring `app/`.

## Logging

- Logs go to stderr, in the format from `configs/system/server.json`. These repos only write logs. A real project ships them to an error tracker such as Sentry, with a bot that triages the issues.
- Pick each log level for its case:
  - A bug that someone must fix logs at ERROR, or raises and fails the request, which also logs at ERROR. Error trackers turn ERROR logs and unhandled exceptions into issues by default, and WARNING only into context. The level stays in code, with a comment saying why: lowering it would hide bugs from the error tracker. Example: a rejected telemetry event.
  - An expected problem, such as a provider timeout that is retried, takes its level from the config of the feature that logs it. It can be anything from INFO to ERROR: an occasional timeout is noise, while frequent ones need attention, and the right level depends on how often it happens.
  - Progress and diagnostics log at INFO or DEBUG.
- Any other level that someone may want to change also goes in a config under `configs/`.
