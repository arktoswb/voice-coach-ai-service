"""Agent calls made by hand, from scripts/call_agent/ or web_tools/call_agent/,
rather than by service code serving a client.

call_and_describe() runs the agent through the core, waiting for experiment
variants, and answers with the logged control call and variant calls as plain
data. The caller gives it a session on a migrated DB: the script
migrates once per run, the web tool once at startup. describe_agents() lists
what can be run. user_context() reads a user's artifacts as an artifact task
would give them to the agent. with_api_key() swaps in a provider key typed by
a person, used for that call only and never stored.
"""

import json
from typing import Any

from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import AppConfig, ConfigError, ImageRoute, Route, VideoRoute
from app.models import AgentCall, AgentCallSource, AgentCallStatus, User
from app.services.agents.core import (
    AgentCallError,
    UnknownUserError,
    VariantRuns,
    run_agent,
)
from app.services.agents.providers import Providers
from app.services.agents.registry import AGENTS
from app.services.artifacts import service
from app.services.artifacts.document import ArtifactDraft


def describe_agents(config: AppConfig) -> dict[str, Any]:
    """Each registered agent with its config, input schema and experiments."""
    routes = config.providers.routes
    experiments = config.providers.experiments.experiments
    described: dict[str, Any] = {}
    for name, spec in AGENTS.items():
        agent = config.agents.root[name]
        route_name = agent.route_name(routes)
        route: Route | ImageRoute | VideoRoute = (
            routes.routes[route_name]
            if agent.image_route is None
            else routes.image_routes[route_name]
        )
        described[name] = {
            "description": agent.description,
            "effort": agent.effort,
            "route": route_name,
            "draws": agent.image_route is not None,
            "model": route.model,
            "route_settings": route.settings,
            "call_settings": routes.calls.with_overrides(agent.calls).model_dump(
                mode="json"
            ),
            "input_schema": spec.input_model.model_json_schema(),
            "experiments": [
                {
                    "id": e.id,
                    "enabled": e.enabled,
                    "variants": [v.id for v in e.variants],
                }
                for e in experiments
                if e.agent == name
            ],
        }
    return described


def user_context(db: Session, config: AppConfig, user_id: int) -> list[Any]:
    """The context_artifacts an artifact task would give the agent for this
    user: their artifacts with ai_can_read on, newest first, as many as the
    artifact tasks config allows. Raises UnknownUserError."""
    user = db.get(User, user_id)
    if user is None:
        raise UnknownUserError(f"No user with id {user_id}")
    limit = config.artifact_tasks.context.max_artifacts
    return [
        ArtifactDraft.of(document).model_dump(mode="json")
        for _, document in service.ai_readable(db, user, limit=limit)
    ]


def describe_providers(config: AppConfig) -> list[dict[str, Any]]:
    """Implemented providers, the secret each needs, and whether it is set."""
    return [
        {
            "name": name,
            "secret": info.api_key_secret,
            "configured": getattr(config.secrets, info.api_key_secret) is not None,
        }
        for name, info in config.providers.routes.providers.items()
        if info.implemented and info.api_key_secret is not None
    ]


def with_api_key(config: AppConfig, provider: str, key: str) -> AppConfig:
    """The config with the provider's secret set to key."""
    info = config.providers.routes.providers.get(provider)
    if info is None or info.api_key_secret is None:
        raise ConfigError(f"Provider {provider} takes no key")
    secrets = config.secrets.model_copy(update={info.api_key_secret: SecretStr(key)})
    return config.model_copy(update={"secrets": secrets})


def _describe_call(call: AgentCall) -> dict[str, Any]:
    described: dict[str, Any] = {
        "call_id": call.id,
        "status": call.status,
        "experiment": call.experiment,
        "variant": call.variant,
        "prompt_variant": call.prompt_variant,
        "route": call.route,
        "model": call.model,
        "latency_ms": call.latency_ms,
        "tokens_input": call.tokens_input,
        "tokens_output": call.tokens_output,
        "model_input": json.loads(call.model_input),
    }
    if call.status == AgentCallStatus.SUCCEEDED and call.output is not None:
        # Validated against the output schema before the row was written.
        described["output"] = json.loads(call.output)
    else:
        described["raw_output"] = call.output
        described["error"] = call.error
    return described


def call_and_describe(
    db: Session,
    config: AppConfig,
    providers: Providers,
    name: str,
    agent_input: dict[str, Any],
    *,
    user_id: int | None = None,
    experiment_id: str | None = None,
    source: AgentCallSource = AgentCallSource.SCRIPT,
) -> dict[str, Any]:
    """Run the agent, wait for its experiment's variants, and describe the
    control call, failed or not, with its variant calls under "variants".
    Raises AgentNotFoundError, ValidationError and the other ValueErrors of
    run_agent()."""
    try:
        call_id = run_agent(
            db,
            config,
            providers,
            name,
            agent_input,
            user_id=user_id,
            source=source,
            experiment_id=experiment_id,
            variant_runs=VariantRuns.WAIT,
        ).call_id
    except AgentCallError as error:
        call_id = error.call_id
    control = db.get(AgentCall, call_id)
    assert control is not None  # run_agent committed it
    variants = db.scalars(
        select(AgentCall)
        .where(AgentCall.control_call_id == call_id)
        .order_by(AgentCall.id)
    )
    return {
        **_describe_call(control),
        "variants": [_describe_call(variant) for variant in variants],
    }
