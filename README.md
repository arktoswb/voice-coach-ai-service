# Voice Coach AI service

This is an open-sourced backend service for an agentic app that generates commands and drills. You describe what you want in a sentence, an AI agent turns it into a routine of steps, and the coach plays it step by step in one of 12 voices, listening for voice commands. Use cases:

- Twister with your own commands, such as "head on color".
- Exercise routines and workouts.
- Pose training, such as yoga.
- Language learning: a phrase, time to answer, then the translation.
- Any question drills. Try trigonometry questions for example.

Beyond the app, the repo is an example of keeping an agentic, vibe-coded project maintainable:

- `REPO_ARCHITECTURE.md` says where every file goes, including folders that do not exist yet, and every session reads it first.
- Business logic lives in `configs/`, each file checked by a typed model at startup. Most code is boilerplate that implements configs, so most changes are config edits.
- `CLAUDE.md` gives each session a routine: what to read at the start, and at the end what to log in `configs/versions.json`, which docs to update, and which checks to run.
- `configs/versions.json` keeps released API versions compatible, and every call names the version its client was built against.
- `integration_docs/` is the contract with the other repos, and `strategy_docs/DECISIONS.md` says why things are the way they are.

See [REPO_ARCHITECTURE.md](REPO_ARCHITECTURE.md).

This repo is the DB and API service. It's a simplified example repo, not a launched product - it runs on your own computer. The website and the analytics service are its clients.

## Screenshots

The analytics dashboards, fed by this service's change feed:

![Analytics dashboards overview](screenshots/dashboards_overview.png)

The local web page that runs any agent by hand:

![Call agent web tool](screenshots/call_agent_web_tool.png)

## What is included

- Users who log in by picking or typing a name, with settings: color theme and coach voice.
- Coach artifacts: create, edit, delete, undo changes, and a per-artifact permission settings on whether AI may read it.
- AI create and remake of an artifact with OpenAI, as tasks the client polls.
- Text to speech for the coach's voice through Google Cloud, cached on disk.
- Session Log of finished coach sessions, feature requests and contact messages.
- Telemetry from clients and the server, and a change feed the analytics service reads incrementally.
- Agent configs with model routes by effort and A/B experiments, every agent call logged. Scripts and a local web page run any agent by hand.

It needs two keys, set in `.env`:

- `OPENAI_API_KEY`, for AI create and remake.
- `GOOGLE_CLOUD_TTS_API_KEY`, for the coach's voice.

A third, `ANALYTICS_API_KEY`, is any random string shared with the analytics service. Each key and how to get it is in `configs/secrets.json`. Without a key, only the features that use it fail.

## What is not included

A real product would add:

- OAuth or another real login. Here anyone can log in as any name.
- Hosting.
- Images for exercises and poses.
- Privacy controls.
- Log shipping to a service such as Sentry, with a bot that triages the issues. Here logs only go to stderr.

## Other repos

- [Analytics](https://github.com/arktoswb/voice-coach-ai-analytics): own DB, service and dashboard, fed by the change feed.
- Website: the web client, with a working microphone. Link to come.
- Mobile app: a Unity app that runs without this service, built with your own keys. Link to come.

## Run locally

Needs [uv](https://docs.astral.sh/uv/getting-started/installation/). It installs the right Python by itself.

```bash
uv sync          # install
uv run serve     # run at http://127.0.0.1:8000 (API docs at /docs)
```

The first run creates the SQLite DB in `data/`, and every start migrates it to the latest schema.

Copy `.env.example` to `.env` and fill in the keys you have. Each one is described in `configs/secrets.json`.

## Run an agent

```bash
uv run python scripts/call_agent/call_agent.py --list
uv run python scripts/call_agent/call_agent.py provider_check @scripts/call_agent/examples/provider_check.json
```

Or from a page: `uv run python web_tools/call_agent/server.py`, then open http://127.0.0.1:8001. Pick an agent and an example to start from, edit the input, optionally pick an experiment to run its variants after the control, and paste a key there instead of putting it in `.env`.

Without a key in the page, calls use `OPENAI_API_KEY` from `.env`. Each call is logged in the `agent_calls` table.

## License

MIT. See `LICENSE`.
