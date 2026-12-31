"""The agent core: run an agent and log every call.

run_agent() looks the agent up and validates its input. Then it runs the
control: the route for the agent's effort and the agent's own prompts. It fills
in the prompts, calls the provider, retrying failures the provider marks
retryable, validates the answer against the output schema and writes one
agent_calls row, whatever the outcome. The caller gets the control's answer.
Retries, timeouts and log levels come from the agent's call settings: the
routes config's defaults with the agent config's overrides.

If the agent has an enabled experiment, each variant then runs on the same
input, one after another, after the control has finished. Their answers are
only logged, each row linked to the control's, for analytics to compare. The
service runs them in a background thread so the caller does not wait; scripts
wait for them. No streaming: a call returns when the answer is complete.
"""

import json
import logging
import threading
import time
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import (
    CONTROL_VARIANT,
    AgentConfig,
    AppConfig,
    CallSettings,
    Experiment,
    Variant,
)
from app.models import AgentCall, AgentCallSource, AgentCallStatus, User
from app.services.agents.providers import (
    Provider,
    ProviderAnswer,
    ProviderError,
    ProviderRequest,
    Providers,
)
from app.services.agents.registry import get_agent
from app.services.agents.spec import AgentSpec, render_prompt
from app.services.analytics_change_feed.recorder import record_upsert

logger = logging.getLogger(__name__)


class AgentNotFoundError(Exception):
    """No agent of that name, or no experiment of that id for the agent."""


class UnknownUserError(ValueError):
    """The call names a user who does not exist."""


class AgentCallError(Exception):
    """The control call failed. It is logged in agent_calls as call_id."""

    def __init__(self, call_id: int, status: AgentCallStatus, error: str) -> None:
        super().__init__(f"Agent call {call_id} {status}: {error}")
        self.call_id = call_id
        self.status = status
        self.error = error


class VariantRuns(StrEnum):
    """When experiment variants run, always after the control."""

    # In a thread, after run_agent() has returned the control's answer.
    BACKGROUND = "background"
    # Before run_agent() returns, so the caller can read their rows.
    WAIT = "wait"


@dataclass(frozen=True)
class AgentResult:
    output: BaseModel
    call_id: int
    experiment: str | None
    model: str
    # The thread running the variants, when they run in the background.
    variants_thread: threading.Thread | None


@dataclass(frozen=True)
class _Run:
    """What is the same for every call of one run: control and variants."""

    config: AppConfig
    providers: Providers
    spec: AgentSpec
    agent_config: AgentConfig
    settings: CallSettings
    agent_input: BaseModel
    experiment: Experiment | None
    user_id: int | None
    source: AgentCallSource


def _level(name: str) -> int:
    return logging.getLevelNamesMapping()[name]


def _complete_with_retries(
    provider: Provider, request: ProviderRequest, run: _Run, variant_id: str | None
) -> ProviderAnswer:
    """The provider's answer, retrying retryable failures up to max_retries
    times. Raises the last ProviderError."""
    settings = run.settings
    for retry in range(settings.max_retries + 1):
        try:
            return provider.complete(request)
        except ProviderError as error:
            if not error.retryable or retry == settings.max_retries:
                raise
            delay = settings.retry_delay_seconds * 2**retry
            logger.log(
                _level(settings.failure_per_retry_log_level),
                "Agent %s (variant %s) attempt %s of %s failed, retrying in %ss: %s",
                run.spec.name,
                variant_id,
                retry + 1,
                settings.max_retries + 1,
                delay,
                error,
            )
            time.sleep(delay)
    raise AssertionError("the loop returns or raises")


def _call_once(
    db: Session, run: _Run, variant: Variant | None, control_call_id: int | None
) -> tuple[AgentCall, BaseModel | None]:
    """One provider call, logged. variant None is the control."""
    routes = run.config.providers.routes
    route_name = (
        variant.route
        if variant and variant.route
        else routes.by_effort[run.agent_config.effort]
    )
    route = routes.usable_route(route_name)
    if variant is not None:
        # Checked when the config loaded: the result is a valid route.
        route = route.with_settings(variant.settings)
    prompt_variant = variant.prompt_variant if variant else None
    prompt = render_prompt(run.agent_config, prompt_variant, run.agent_input)
    if run.experiment is None:
        variant_id = None
    else:
        variant_id = variant.id if variant else CONTROL_VARIANT

    call = AgentCall(
        agent=run.spec.name,
        experiment=run.experiment.id if run.experiment else None,
        variant=variant_id,
        control_call_id=control_call_id,
        prompt_variant=prompt_variant,
        route=route_name,
        provider=route.provider,
        model=route.model,
        input=run.agent_input.model_dump_json(),
        model_input=json.dumps(
            {"system": prompt.system, "user": prompt.user, "settings": route.settings}
        ),
        source=run.source,
        # Looked up by the insert itself: null when the user was deleted while
        # the provider answered, where the id would break the foreign key.
        user_id=select(User.id).where(User.id == run.user_id).scalar_subquery(),
    )
    output: BaseModel | None = None
    started = time.perf_counter()
    try:
        provider = run.providers.get(route.provider)
        if provider is None:
            raise ProviderError(f"Provider {route.provider} is not set up")
        request = ProviderRequest(
            model=route.model,
            timeout_seconds=run.settings.timeout_per_retry_seconds,
            reasoning_effort=route.reasoning_effort,
            max_output_tokens=route.max_output_tokens,
            temperature=route.temperature,
            system_prompt=prompt.system,
            user_prompt=prompt.user,
            output_schema=run.spec.output_model,
        )
        answer = _complete_with_retries(provider, request, run, variant_id)
        call.output = answer.text
        call.tokens_input = answer.tokens_input
        call.tokens_output = answer.tokens_output
        output = run.spec.output_model.model_validate_json(answer.text)
        call.status = AgentCallStatus.SUCCEEDED
    except ProviderError as error:
        call.status = AgentCallStatus.PROVIDER_FAILED
        call.error = str(error)
    except ValidationError as error:
        call.status = AgentCallStatus.INVALID_OUTPUT
        call.error = str(error)
    call.latency_ms = round((time.perf_counter() - started) * 1000)
    db.add(call)
    record_upsert(db, run.config, call)
    db.commit()

    if output is None:
        logger.log(
            _level(run.settings.failure_per_call_log_level),
            "Agent %s call %s (variant %s) %s: %s",
            call.agent,
            call.id,
            variant_id,
            call.status,
            call.error,
        )
    return call, output


def _run_variants(db: Session, run: _Run, control_call_id: int) -> None:
    assert run.experiment is not None
    for variant in run.experiment.variants:
        _call_once(db, run, variant, control_call_id)


def _run_variants_in_thread(
    factory: sessionmaker[Session], run: _Run, control_call_id: int
) -> None:
    try:
        with factory() as db:
            _run_variants(db, run, control_call_id)
    except Exception:
        # ERROR: provider failures are logged in their rows and never get here,
        # so this is a bug. Lowering the level would hide it from the error
        # tracker.
        logger.exception("Experiment variants of call %s crashed", control_call_id)


def _find_experiment(
    config: AppConfig, agent: str, experiment_id: str | None
) -> Experiment | None:
    experiments = config.providers.experiments
    if experiment_id is None:
        return experiments.enabled_for(agent)
    experiment = experiments.find(experiment_id)
    if experiment is None or experiment.agent != agent:
        raise AgentNotFoundError(f"Agent {agent} has no experiment {experiment_id}")
    return experiment


def run_agent(
    db: Session,
    config: AppConfig,
    providers: Providers,
    name: str,
    agent_input: BaseModel | dict[str, Any],
    *,
    user_id: int | None = None,
    source: AgentCallSource = AgentCallSource.SERVICE,
    experiment_id: str | None = None,
    variant_runs: VariantRuns = VariantRuns.BACKGROUND,
) -> AgentResult:
    """Run the agent's control call, then its experiment's variants, and log
    each. experiment_id runs that experiment even when it is disabled, as
    scripts do; by default the agent's enabled experiment runs, if any.

    Raises AgentNotFoundError for an unknown agent or experiment,
    ValidationError for input that does not fit the agent's input model,
    UnknownUserError for a user_id with no user (none of these is logged), and
    AgentCallError when the control call fails. Variants run even then."""
    spec = get_agent(name)
    agent_config = config.agents.get(name)
    if spec is None or agent_config is None:
        raise AgentNotFoundError(f"No agent named {name}")
    if isinstance(agent_input, BaseModel):
        parsed_input = spec.input_model.model_validate(agent_input.model_dump())
    else:
        defaults = spec.input_defaults(config) if spec.input_defaults else {}
        parsed_input = spec.input_model.model_validate({**defaults, **agent_input})
    experiment = _find_experiment(config, name, experiment_id)

    # Checked before the provider call: the log row's foreign key would
    # otherwise fail on commit, after the call was made and paid for.
    if user_id is not None and db.get(User, user_id) is None:
        raise UnknownUserError(f"No user with id {user_id}")

    run = _Run(
        config=config,
        providers=providers,
        spec=spec,
        agent_config=agent_config,
        settings=config.providers.routes.calls.with_overrides(agent_config.calls),
        agent_input=parsed_input,
        experiment=experiment,
        user_id=user_id,
        source=source,
    )
    control, output = _call_once(db, run, None, None)

    thread = None
    if experiment is not None:
        if variant_runs is VariantRuns.WAIT:
            _run_variants(db, run, control.id)
        else:
            factory = sessionmaker(bind=db.get_bind(), expire_on_commit=False)
            thread = threading.Thread(
                target=_run_variants_in_thread,
                args=(factory, run, control.id),
                name=f"agent-variants-{control.id}",
                daemon=True,
            )
            thread.start()

    if output is None:
        raise AgentCallError(
            control.id, AgentCallStatus(control.status), control.error or ""
        )
    return AgentResult(
        output=output,
        call_id=control.id,
        experiment=control.experiment,
        model=control.model,
        variants_thread=thread,
    )
