# Voice Coach AI service

DB and API service for Voice Coach AI: users, coach artifacts, the agents that create and remake them, the Session Log, coach voices with text to speech, and feature requests and contact messages. Clients are the website and the analytics service, in their own repos. Runs on your own computer.

Status: in development. See `configs/versions.json` for what is done.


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

Or from a page: `uv run python web_tools/call_agent/server.py`, then open http://127.0.0.1:8001. Pick an agent and an example to start from (its example file, or that input with a create box example prompt, or for a remake one of the artifact's remake placeholders), edit the input, optionally pick an experiment to run its variants after the control, and paste a key there instead of putting it in `.env`.

Without a key in the page, calls use `OPENAI_API_KEY` from `.env`. Each call is logged in the `agent_calls` table.

## License

MIT. See `LICENSE`.
