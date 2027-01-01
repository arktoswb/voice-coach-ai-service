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

An agent that draws goes the same way, on an image route. Its reference image
is read before the first call, and each image or video drawn is saved in the
same transaction as its agent_calls row, whose output names it.

An agent whose spec has complete_input may run another agent first, through
run_agent() too, so that call is logged as its own.
"""

import json
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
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
    ImageRoute,
    Route,
    Variant,
    VideoRoute,
)
from app.models import AgentCall, AgentCallSource, AgentCallStatus, User
from app.services.agents.providers import (
    DrawnAnswer,
    ImageRequest,
    ProviderError,
    ProviderRequest,
    Providers,
    VideoRequest,
)
from app.services.agents.registry import get_agent
from app.services.agents.spec import AgentSpec, GeneratedMedia, Prompt, render_prompt
from app.services.analytics_change_feed.recorder import record_upsert
from app.services.media.files import InvalidMediaError
from app.services.media.store import (
    ImageReference,
    LoadedReference,
    OwnerDeletedError,
    add_media,
    load_reference,
)
from app.services.media.video import background_color, to_clip, widen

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
    # For an agent that draws: the reference image and what the input calls it.
    reference: tuple[ImageReference, LoadedReference] | None


def _level(name: str) -> int:
    return logging.getLevelNamesMapping()[name]


def _with_retries[Answer](
    send: Callable[[], Answer], run: _Run, variant_id: str | None
) -> Answer:
    """The provider's answer, retrying retryable failures up to max_retries
    times. Raises the last ProviderError."""
    settings = run.settings
    for retry in range(settings.max_retries + 1):
        try:
            return send()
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


def _route(
    run: _Run, variant: Variant | None
) -> tuple[str, Route | ImageRoute | VideoRoute]:
    """The name and the route of a call, with the variant's settings."""
    routes = run.config.providers.routes
    name = (
        variant.route
        if variant and variant.route
        else run.agent_config.route_name(routes)
    )
    if run.agent_config.image_route is not None:
        return name, routes.usable_image_route(name)
    route = routes.usable_route(name)
    if variant is not None:
        # Checked when the config loaded: the result is a valid route.
        route = route.with_settings(variant.settings)
    return name, route


def _draw(
    run: _Run, route: ImageRoute | VideoRoute, prompt: Prompt, variant_id: str | None
) -> DrawnAnswer:
    """What the route's provider draws: an image, or a clip ready to show.
    Raises ProviderError and InvalidMediaError."""
    provider = run.providers[route.provider]
    timeout = run.settings.timeout_per_retry_seconds
    # These APIs take one prompt, with no system message.
    text = "\n\n".join(p for p in (prompt.system, prompt.user) if p)
    assert run.reference is not None  # run_agent loads it
    reference = run.reference[1]
    if isinstance(route, ImageRoute):
        image = ImageRequest(
            route=route, timeout_seconds=timeout, prompt=text, reference=reference.file
        )
        return _with_retries(lambda: provider.draw(image), run, variant_id)
    assert run.spec.clip_of is not None  # every agent that draws videos
    clip = run.spec.clip_of(run.agent_input)
    video = VideoRequest(
        route=route,
        timeout_seconds=timeout,
        prompt=text,
        reference=widen(reference.file, route, is_clip=reference.is_clip),
        starts_as_reference=reference.at_rest,
        seconds=min(max(clip.seconds, route.min_seconds), route.max_seconds),
    )
    drawn = _with_retries(lambda: provider.film(video), run, variant_id)
    # The background gets the color it has in the reference image.
    made = to_clip(drawn.data, route, clip.pace, background_color(reference.file))
    return replace(drawn, data=made)


def _answer(
    db: Session,
    run: _Run,
    route: Route | ImageRoute | VideoRoute,
    prompt: Prompt,
    variant_id: str | None,
    call: AgentCall,
) -> None:
    """Send the call to its provider and fill in its output and tokens. Saves
    what an agent that draws drew, without committing."""
    provider = run.providers.get(route.provider)
    if provider is None:
        raise ProviderError(f"Provider {route.provider} is not set up")
    if not isinstance(route, Route):
        drawn = _draw(run, route, prompt, variant_id)
        call.tokens_input = drawn.tokens_input
        call.tokens_output = drawn.tokens_output
        media_id = add_media(db, drawn.data, route.kind, run.user_id)
        call.output = GeneratedMedia(
            media_id=media_id, kind=route.kind
        ).model_dump_json()
        return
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
    answer = _with_retries(lambda: provider.complete(request), run, variant_id)
    call.output = answer.text
    call.tokens_input = answer.tokens_input
    call.tokens_output = answer.tokens_output


def _call_once(
    db: Session, run: _Run, variant: Variant | None, control_call_id: int | None
) -> tuple[AgentCall, BaseModel | None]:
    """One provider call, logged. variant None is the control."""
    route_name, route = _route(run, variant)
    prompt_variant = variant.prompt_variant if variant else None
    prompt = render_prompt(run.agent_config, prompt_variant, run.agent_input)
    if run.experiment is None:
        variant_id = None
    else:
        variant_id = variant.id if variant else CONTROL_VARIANT

    model_input: dict[str, Any] = {
        "system": prompt.system,
        "user": prompt.user,
        "settings": route.settings,
    }
    if run.reference is not None:
        model_input["reference"] = run.reference[0].model_dump(mode="json")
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
        model_input=json.dumps(model_input),
        source=run.source,
        # Looked up by the insert itself: null when the user was deleted while
        # the provider answered, where the id would break the foreign key.
        user_id=select(User.id).where(User.id == run.user_id).scalar_subquery(),
    )
    output: BaseModel | None = None
    started = time.perf_counter()
    try:
        _answer(db, run, route, prompt, variant_id, call)
        output = run.spec.output_model.model_validate_json(call.output or "")
        call.status = AgentCallStatus.SUCCEEDED
    except ProviderError as error:
        call.status = AgentCallStatus.PROVIDER_FAILED
        call.error = str(error)
    except (ValidationError, InvalidMediaError, OwnerDeletedError) as error:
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
    UnknownUserError for a user_id with no user, UnknownReferenceError for a
    reference image that does not exist (none of these is logged), and
    AgentCallError when the control call fails. Variants run even then. It is
    also raised when the agent needs another agent's answer and that call
    fails, and the agent is then not called."""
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

    reference = None
    if spec.reference_of is not None:
        named = spec.reference_of(parsed_input)
        reference = (named, load_reference(db, config, named))

    if spec.complete_input is not None:

        def run_other(other: str, other_input: BaseModel) -> BaseModel:
            return run_agent(
                db,
                config,
                providers,
                other,
                other_input,
                user_id=user_id,
                source=source,
                variant_runs=variant_runs,
            ).output

        parsed_input = spec.complete_input(parsed_input, run_other)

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
        reference=reference,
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
