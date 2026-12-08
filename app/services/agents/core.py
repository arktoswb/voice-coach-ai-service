"""The agent core: run one agent call and log it.

run_agent() looks the agent up, validates its input, assigns an experiment
variant if the agent has an enabled experiment, picks the route (the variant's,
or the one for the agent's effort), fills in the prompts, calls the provider,
validates the answer against the output schema and writes one agent_calls row,
whatever the outcome. No streaming: a call returns when the answer is complete.
"""

import hashlib
import json
import logging
import random
import time
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ValidationError
from sqlalchemy.orm import Session

from app.core.config import (
    SHARES_TOTAL,
    AppConfig,
    Experiment,
    ExperimentsConfig,
    Variant,
)
from app.models import AgentCall, AgentCallSource, AgentCallStatus, User
from app.services.agents.providers import ProviderError, ProviderRequest, Providers
from app.services.agents.registry import get_agent
from app.services.agents.spec import render_prompt

logger = logging.getLogger(__name__)


class AgentNotFoundError(Exception):
    """No agent of that name, or no variant of that name to force."""


class UnknownUserError(ValueError):
    """The call names a user who does not exist."""


class AgentCallError(Exception):
    """The call failed. It is logged in agent_calls as call_id."""

    def __init__(self, call_id: int, status: AgentCallStatus, error: str) -> None:
        super().__init__(f"Agent call {call_id} {status}: {error}")
        self.call_id = call_id
        self.status = status
        self.error = error


@dataclass(frozen=True)
class AgentResult:
    output: BaseModel
    call_id: int
    experiment: str | None
    variant: str | None
    model: str


@dataclass(frozen=True)
class ForcedVariant:
    """Run a variant by id, even of a disabled experiment, as scripts do."""

    experiment: str
    variant: str


def assign_variant(
    experiments: ExperimentsConfig,
    agent: str,
    subject: str | None,
    forced: ForcedVariant | None = None,
) -> tuple[Experiment, Variant] | None:
    """The experiment and variant for a call of the agent, or None when it has
    no enabled experiment. The same subject always gets the same variant."""
    if forced is not None:
        experiment = experiments.find(forced.experiment)
        variant = experiment.find_variant(forced.variant) if experiment else None
        if experiment is None or variant is None or experiment.agent != agent:
            raise AgentNotFoundError(
                f"Agent {agent} has no experiment variant "
                f"{forced.experiment}:{forced.variant}"
            )
        return experiment, variant
    experiment = experiments.enabled_for(agent)
    if experiment is None:
        return None
    if subject is None:
        point = random.randrange(SHARES_TOTAL)
    else:
        digest = hashlib.sha256(f"{experiment.id}:{subject}".encode()).digest()
        point = int.from_bytes(digest[:8]) % SHARES_TOTAL
    for variant in experiment.variants:
        if point < variant.share:
            return experiment, variant
        point -= variant.share
    raise AssertionError("shares add up to SHARES_TOTAL")  # checked by the config


def run_agent(
    db: Session,
    config: AppConfig,
    providers: Providers,
    name: str,
    agent_input: BaseModel | dict[str, Any],
    *,
    user_id: int | None = None,
    source: AgentCallSource = AgentCallSource.SERVICE,
    forced_variant: ForcedVariant | None = None,
) -> AgentResult:
    """Run the agent and log the call. Raises AgentNotFoundError for an
    unknown agent, ValidationError for input that does not fit its input model,
    UnknownUserError for a user_id with no user (none of these is logged), and
    AgentCallError when the call fails."""
    spec = get_agent(name)
    agent_config = config.agents.get(name)
    if spec is None or agent_config is None:
        raise AgentNotFoundError(f"No agent named {name}")
    parsed_input = spec.input_model.model_validate(
        agent_input.model_dump() if isinstance(agent_input, BaseModel) else agent_input
    )

    # Checked before the provider call: the log row's foreign key would
    # otherwise fail on commit, after the call was made and paid for.
    if user_id is not None and db.get(User, user_id) is None:
        raise UnknownUserError(f"No user with id {user_id}")

    routes = config.providers.routes
    subject = None if user_id is None else str(user_id)
    assigned = assign_variant(
        config.providers.experiments, name, subject, forced_variant
    )
    experiment, variant = assigned if assigned else (None, None)
    route_name = (
        variant.route
        if variant and variant.route
        else routes.by_effort[agent_config.effort]
    )
    route = routes.usable_route(route_name)
    prompt_variant = variant.prompt_variant if variant else None
    prompt = render_prompt(agent_config, prompt_variant, parsed_input)

    call = AgentCall(
        agent=name,
        experiment=experiment.id if experiment else None,
        variant=variant.id if variant else None,
        prompt_variant=prompt_variant,
        route=route_name,
        provider=route.provider,
        model=route.model,
        input=parsed_input.model_dump_json(),
        model_input=json.dumps(
            {"system": prompt.system, "user": prompt.user, "settings": route.settings}
        ),
        source=source,
        user_id=user_id,
    )
    output: BaseModel | None = None
    started = time.perf_counter()
    try:
        provider = providers.get(route.provider)
        if provider is None:
            raise ProviderError(f"Provider {route.provider} is not set up")
        answer = provider.complete(
            ProviderRequest(
                model=route.model,
                reasoning_effort=route.reasoning_effort,
                max_output_tokens=route.max_output_tokens,
                temperature=route.temperature,
                system_prompt=prompt.system,
                user_prompt=prompt.user,
                output_schema=spec.output_model,
            )
        )
        call.output = answer.text
        call.tokens_input = answer.tokens_input
        call.tokens_output = answer.tokens_output
        output = spec.output_model.model_validate_json(answer.text)
        call.status = AgentCallStatus.SUCCEEDED
    except ProviderError as error:
        call.status = AgentCallStatus.PROVIDER_FAILED
        call.error = str(error)
    except ValidationError as error:
        call.status = AgentCallStatus.INVALID_OUTPUT
        call.error = str(error)
    call.latency_ms = round((time.perf_counter() - started) * 1000)
    db.add(call)
    db.commit()

    if output is None:
        status = AgentCallStatus(call.status)
        error_text = call.error or ""
        level = logging.getLevelNamesMapping()[routes.calls.failure_log_level]
        logger.log(level, "Agent %s call %s %s: %s", name, call.id, status, error_text)
        raise AgentCallError(call.id, status, error_text)
    return AgentResult(
        output=output,
        call_id=call.id,
        experiment=call.experiment,
        variant=call.variant,
        model=call.model,
    )
