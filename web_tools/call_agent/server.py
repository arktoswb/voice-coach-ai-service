"""A local page to run any registered agent: pick it, give its input as JSON,
optionally an experiment and a provider key, and read the logged
control call with its experiment variant calls. The input can start from an
example: the agent's file in scripts/call_agent/examples/, or that input with
a create box example prompt, or for a remake one of the artifact's remake
placeholders.

For an agent that reads the user's artifacts, the input holds only what the
user typed. The page sets context_artifacts apart: none, those of a user in
the DB as an artifact task reads them, or a JSON list, which starts from the
example file's. With a user's artifacts, the call can also be logged for that
user; otherwise it is logged with no user. The rules come from config unless
the page overrides them.

    uv run python web_tools/call_agent/server.py

An agent that draws has its reference image picked from the default images and
the newest images in the DB, and its drawings are shown, a video playing. To
compare image models side by side, run the agent's experiment.

Then open the address it prints. It runs apart from the service, on the host
and port of the web tools config, and calls agents the same way as
scripts/call_agent/: logged in agent_calls with source "script". A key typed in
the page is used for that call only. It is not stored or logged; the page keeps
it in the browser tab's session storage until the tab is closed.
"""

import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import REPO_ROOT, AppConfig, ConfigError, load_config
from app.core.database import make_engine, make_session_factory, upgrade
from app.core.ranges import ranged_response
from app.models import Media
from app.services.agents.core import AgentNotFoundError
from app.services.agents.manual_calls import (
    call_and_describe,
    describe_agents,
    describe_providers,
    user_context,
    with_api_key,
)
from app.services.agents.providers import Providers, make_providers
from app.services.agents.registry import AGENTS
from app.services.media.store import (
    ImageReference,
    ReferenceType,
    UnknownReferenceError,
    load_reference,
    read_media,
)

PAGE = Path(__file__).with_name("index.html")
EXAMPLES = REPO_ROOT / "scripts" / "call_agent" / "examples"
# Input fields the page sets apart from the input box.
CONTEXT = "context_artifacts"
RULES = "rules"


class ContextSource(StrEnum):
    EMPTY = "empty"
    USER = "user"
    JSON = "json"


class ContextBody(BaseModel):
    source: ContextSource = ContextSource.EMPTY
    # For source user: whose artifacts to read.
    user_id: int | None = None
    # For source json.
    artifacts: list[Any] = Field(default_factory=list)


class CallBody(BaseModel):
    agent: str
    input: dict[str, Any]
    # For an agent with context_artifacts. None leaves the input as given.
    context: ContextBody | None = None
    # Rules in place of the configured ones, for an agent with rules.
    rules: dict[str, Any] | None = None
    # An experiment to run, even when disabled. None runs the enabled one.
    experiment: str | None = None
    user_id: int | None = None
    # Provider name to key. An empty key falls back to the one in .env.
    api_keys: dict[str, str] = Field(default_factory=dict)


def _fields(agent: str) -> set[str]:
    return set(AGENTS[agent].input_model.model_fields)


def _example_file(agent: str) -> dict[str, Any] | None:
    path = EXAMPLES / f"{agent}.json"
    if not path.exists():
        return None
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return data


def _set_apart(config: AppConfig) -> dict[str, dict[str, Any]]:
    """For each agent, the fields the page sets apart from the input box, with
    what the page starts them from: context_artifacts from the example file,
    rules from config."""
    set_apart: dict[str, dict[str, Any]] = {}
    for name, spec in AGENTS.items():
        fields = _fields(name)
        defaults = spec.input_defaults(config) if spec.input_defaults else {}
        example = _example_file(name) or {}
        agent: dict[str, Any] = {}
        if CONTEXT in fields:
            agent[CONTEXT] = example.get(CONTEXT, [])
        if RULES in fields and RULES in defaults:
            agent[RULES] = defaults[RULES]
        set_apart[name] = agent
    return set_apart


def _examples(config: AppConfig) -> dict[str, list[dict[str, Any]]]:
    """Inputs to pick from for each agent: its example file, without the
    fields the page sets apart, then that input with each prompt the page
    offers for it. An agent that remakes an artifact
    gets the artifact's remake placeholders; another agent that takes a prompt
    gets the create box example prompts."""
    examples: dict[str, list[dict[str, Any]]] = {}
    for name in AGENTS:
        example = _example_file(name)
        if example is None:
            continue
        base = {k: v for k, v in example.items() if k not in (CONTEXT, RULES)}
        listed = [{"label": f"Example file {name}.json", "input": base}]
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


def _full_input(db: Session, config: AppConfig, body: CallBody) -> dict[str, Any]:
    """The input with the fields the page sets apart put in."""
    agent_input = dict(body.input)
    if body.agent not in AGENTS:
        return agent_input  # call_and_describe answers that no agent has the name
    fields = _fields(body.agent)
    if body.context is not None:
        if CONTEXT not in fields:
            raise ValueError(f"{body.agent} reads no user context")
        context = body.context
        if context.source is ContextSource.USER:
            if context.user_id is None:
                raise ValueError("Give the user id to read the context of")
            agent_input[CONTEXT] = user_context(db, config, context.user_id)
        elif context.source is ContextSource.JSON:
            agent_input[CONTEXT] = context.artifacts
        else:
            agent_input[CONTEXT] = []
    if body.rules is not None:
        if RULES not in fields:
            raise ValueError(f"{body.agent} takes no rules")
        agent_input[RULES] = body.rules
    return agent_input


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
        # Not cached, so a restarted tool always serves the page as it is now.
        return FileResponse(PAGE, headers={"Cache-Control": "no-store"})

    @app.get("/api/agents")
    def agents() -> dict[str, Any]:
        return {
            "agents": describe_agents(config),
            "providers": describe_providers(config),
            "examples": _examples(config),
            "set_apart": _set_apart(config),
        }

    @app.get("/api/references")
    def references() -> dict[str, Any]:
        """The default images, then the newest drawn ones."""
        newest = select(Media.id, Media.kind).order_by(Media.created_at.desc())
        with session_factory() as db:
            drawn = db.execute(newest.limit(config.step_media.references.max_listed))
            return {
                "references": [
                    *(
                        {"type": ReferenceType.DEFAULT, "id": i.id, "name": i.name}
                        for i in config.reference_images.images
                    ),
                    *(
                        {"type": ReferenceType.MEDIA, "id": id, "name": f"Drawn {kind}"}
                        for id, kind in drawn
                    ),
                ]
            }

    @app.get("/api/references/{type}/{id}")
    def reference(type: ReferenceType, id: str) -> Response:
        try:
            with session_factory() as db:
                found = load_reference(db, config, ImageReference(type=type, id=id))
        except UnknownReferenceError as error:
            raise HTTPException(404, str(error)) from error
        return Response(found.file.data, media_type=found.file.content_type)

    @app.get("/api/media/{media_id}")
    def media(media_id: str, range: Annotated[str | None, Header()] = None) -> Response:
        with session_factory() as db:
            image = read_media(db, media_id)
        if image is None:
            raise HTTPException(404, f"No image {media_id}")
        return ranged_response(image.data, image.content_type, range)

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
                agent_input = _full_input(db, config, body)
                return call_and_describe(
                    db,
                    call_config,
                    providers_for(call_config),
                    body.agent,
                    agent_input,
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
