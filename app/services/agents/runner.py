"""Run agents outside a request, for scripts and web tools.

call_and_describe() opens the DB, migrates it, runs the agent through the core
and answers with the logged call as plain data. describe_agents() lists what
can be run. with_api_key() swaps in a provider key typed by a person, used for
that call only and never stored.
"""

import json
from typing import Any

from pydantic import BaseModel, SecretStr

from app.core.config import AppConfig, ConfigError
from app.core.database import make_engine, make_session_factory, upgrade
from app.models import AgentCall, AgentCallSource
from app.services.agents.core import AgentCallError, ForcedVariant, run_agent
from app.services.agents.providers import Providers
from app.services.agents.registry import AGENTS


def describe_agents(config: AppConfig) -> dict[str, Any]:
    """Each registered agent with its config, input schema and the experiment
    variants it can be run with, as EXPERIMENT:VARIANT."""
    routes = config.providers.routes
    experiments = config.providers.experiments.experiments
    described: dict[str, Any] = {}
    for name, spec in AGENTS.items():
        agent = config.agents.root[name]
        described[name] = {
            "description": agent.description,
            "effort": agent.effort,
            "route": routes.by_effort[agent.effort],
            "route_settings": routes.routes[
                routes.by_effort[agent.effort]
            ].model_dump(),
            "input_schema": spec.input_model.model_json_schema(),
            "variants": [
                f"{e.id}:{v.id}"
                for e in experiments
                if e.agent == name
                for v in e.variants
            ],
        }
    return described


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


def parse_variant(text: str | None) -> ForcedVariant | None:
    """EXPERIMENT:VARIANT, or ValueError."""
    if not text:
        return None
    experiment, sep, variant = text.partition(":")
    if not sep or not experiment or not variant:
        raise ValueError("A variant is written EXPERIMENT:VARIANT")
    return ForcedVariant(experiment=experiment, variant=variant)


def _describe_call(call: AgentCall, output: BaseModel | None) -> dict[str, Any]:
    described: dict[str, Any] = {
        "call_id": call.id,
        "status": call.status,
        "experiment": call.experiment,
        "variant": call.variant,
        "route": call.route,
        "model": call.model,
        "reasoning_effort": call.reasoning_effort,
        "max_output_tokens": call.max_output_tokens,
        "temperature": call.temperature,
        "latency_ms": call.latency_ms,
        "tokens_input": call.tokens_input,
        "tokens_output": call.tokens_output,
        "model_input": json.loads(call.model_input),
    }
    if output is not None:
        described["output"] = output.model_dump(mode="json")
    else:
        described["raw_output"] = call.output
        described["error"] = call.error
    return described


def call_and_describe(
    config: AppConfig,
    providers: Providers,
    name: str,
    agent_input: dict[str, Any],
    *,
    user_id: int | None = None,
    forced_variant: ForcedVariant | None = None,
    source: AgentCallSource = AgentCallSource.SCRIPT,
) -> dict[str, Any]:
    """Run the agent and describe the logged call, failed or not. Raises
    AgentNotFoundError and ValidationError like run_agent()."""
    engine = make_engine(config.database.resolved_url)
    upgrade(engine)
    try:
        with make_session_factory(engine)() as db:
            output: BaseModel | None
            try:
                result = run_agent(
                    db,
                    config,
                    providers,
                    name,
                    agent_input,
                    user_id=user_id,
                    source=source,
                    forced_variant=forced_variant,
                )
                call_id, output = result.call_id, result.output
            except AgentCallError as error:
                call_id, output = error.call_id, None
            call = db.get(AgentCall, call_id)
            assert call is not None  # run_agent committed it
            return _describe_call(call, output)
    finally:
        engine.dispose()
