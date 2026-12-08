# Voice Coach AI service

DB and API service for Voice Coach AI: users, coach artifacts, the agents that create and remake them, and the Session Log. Clients are the website and the analytics service, in their own repos. Runs on your own computer.

Status: in development. See `configs/versions.json` for what is done.

## Run locally

Needs [uv](https://docs.astral.sh/uv/getting-started/installation/). It installs the right Python by itself.

```bash
uv sync          # install
uv run serve     # run at http://127.0.0.1:8000 (API docs at /docs)
```

The first run creates the SQLite DB in `data/`, and every start migrates it to the latest schema.

Copy `.env.example` to `.env` and fill in the keys you have. Each one is described in `configs/secrets.json`.

## License

MIT. See `LICENSE`.
