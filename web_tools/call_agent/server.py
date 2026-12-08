"""A local page to run any registered agent: pick it, give its input as JSON,
optionally an experiment, a user id and a provider key, and read the logged
control call with its experiment variant calls. The input can start from an
example: the agent's file in scripts/call_agent/examples/, or that input with
a create box example prompt, or for a remake one of the artifact's remake
placeholders.

    uv run python web_tools/call_agent/server.py

Then open the address it prints. It runs apart from the service, on the host
and port of the web tools config, and calls agents the same way as
scripts/call_agent/: logged in agent_calls with source "script". A key typed in
the page is used for that call only. It is not stored or logged; the page keeps
it in the browser tab's session storage until the tab is closed.
"""

import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, ValidationError

from app.core.config import REPO_ROOT, AppConfig, ConfigError, load_config
from app.core.database import make_engine, make_session_factory, upgrade
from app.services.agents.core import AgentNotFoundError
from app.services.agents.manual_calls import (
    call_and_describe,
    describe_agents,
    describe_providers,
    with_api_key,
)
from app.services.agents.providers import Providers, make_providers
from app.services.agents.registry import AGENTS

PAGE = Path(__file__).with_name("index.html")
EXAMPLES = REPO_ROOT / "scripts" / "call_agent" / "examples"


class CallBody(BaseModel):
    agent: str
    input: dict[str, Any]
    # An experiment to run, even when disabled. None runs the enabled one.
    experiment: str | None = None
    user_id: int | None = None
    # Provider name to key. An empty key falls back to the one in .env.
    api_keys: dict[str, str] = Field(default_factory=dict)


def _examples(config: AppConfig) -> dict[str, list[dict[str, Any]]]:
    """Inputs to pick from for each agent: its example file, then that input
    with each prompt the page offers for it. An agent that remakes an artifact
    gets the artifact's remake placeholders; another agent that takes a prompt
    gets the create box example prompts."""
    examples: dict[str, list[dict[str, Any]]] = {}
    for name in AGENTS:
        path = EXAMPLES / f"{name}.json"
        if not path.exists():
            continue
        base = json.loads(path.read_text(encoding="utf-8"))
        listed = [{"label": f"Example file {path.name}", "input": base}]
        if "prompt" in base:
            artifact = base.get("artifact")
            if isinstance(artifact, dict):
                prompts = [
                    (f"Remake placeholder: {p}", p)
                    for p in artifact.get("remake_placeholders", [])
                ]
            else:
                prompts = [
                    (f"Example prompt: {p.title}", p.prompt)
                    for p in config.example_prompts.prompts
                ]
            listed += [
                {"label": label, "input": {**base, "prompt": prompt}}
                for label, prompt in prompts
            ]
        examples[name] = listed
    return examples


def create_tool_app(
    config: AppConfig,
    providers_for: Callable[[AppConfig], Providers] = make_providers,
) -> FastAPI:
    engine = make_engine(config.database.resolved_url)
    session_factory = make_session_factory(engine)

    # Migrated once, before the server takes requests. Requests run in
    # threads, and migrations must not run in two at once.
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        upgrade(engine)
        yield
        engine.dispose()

    app = FastAPI(title="Call agent", docs_url=None, redoc_url=None, lifespan=lifespan)

    @app.get("/", include_in_schema=False)
    def page() -> FileResponse:
        return FileResponse(PAGE)

    @app.get("/api/agents")
    def agents() -> dict[str, Any]:
        return {
            "agents": describe_agents(config),
            "providers": describe_providers(config),
            "examples": _examples(config),
        }

    # A plain def: FastAPI runs it in a thread, so a slow provider call does
    # not block the server.
    @app.post("/api/call")
    def call(body: CallBody) -> dict[str, Any]:
        call_config = config
        try:
            for provider, key in body.api_keys.items():
                if key.strip():
                    call_config = with_api_key(call_config, provider, key.strip())
            with session_factory() as db:
                return call_and_describe(
                    db,
                    call_config,
                    providers_for(call_config),
                    body.agent,
                    body.input,
                    user_id=body.user_id,
                    experiment_id=body.experiment,
                )
        except AgentNotFoundError as error:
            raise HTTPException(404, str(error)) from error
        except ValidationError as error:
            raise HTTPException(
                422, json.loads(error.json(include_url=False))
            ) from error
        except (ValueError, ConfigError) as error:
            raise HTTPException(422, str(error)) from error

    return app


def main() -> None:
    import uvicorn

    config = load_config()
    tools = config.web_tools
    print(f"Call agent: http://{tools.host}:{tools.port}")
    uvicorn.run(create_tool_app(config), host=tools.host, port=tools.port)


if __name__ == "__main__":
    main()
