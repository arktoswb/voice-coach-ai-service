import base64
import json
import logging
import re
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx2
import openai
import pytest
from openai.lib._pydantic import to_strict_json_schema
from openai.types import Image, ImagesResponse
from pydantic import BaseModel, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import (
    REPO_ROOT,
    AppConfig,
    ConfigError,
    ImageRoute,
    PromptVariant,
    VideoRoute,
    load_config,
)
from app.core.database import make_engine, make_session_factory, upgrade
from app.models import AgentCall, AgentCallSource, AgentCallStatus, Media, User
from app.services.agents.core import (
    AgentCallError,
    AgentNotFoundError,
    UnknownUserError,
    VariantRuns,
    run_agent,
)
from app.services.agents.gemini import GeminiVideoProvider
from app.services.agents.manual_calls import with_api_key
from app.services.agents.providers import (
    ImageRequest,
    OpenAIProvider,
    ProviderError,
    ProviderRequest,
    VideoRequest,
    describe_error,
    is_retryable,
    make_providers,
)
from app.services.agents.registry import AGENTS
from app.services.agents.spec import INPUT_JSON, render_prompt, template_fields
from app.services.artifacts.document import DraftStep
from app.services.media.files import MediaFile
from app.services.media.store import UnknownReferenceError
from tests.fakes import FakeProvider, load_module

QUESTION = {"question": "Why?"}


@pytest.fixture
def db(config: AppConfig) -> Iterator[Session]:
    engine = make_engine(config.database.resolved_url)
    upgrade(engine)
    with make_session_factory(engine)() as session:
        yield session
    engine.dispose()


@pytest.fixture
def fake() -> FakeProvider:
    return FakeProvider()


def _edit(path: Path, change: Callable[[Any], None]) -> None:
    data = json.loads(path.read_text())
    change(data)
    path.write_text(json.dumps(data))


def _experiment(data: Any) -> Any:
    return data["experiments"][0]


def _config_with(
    configs_copy: Path, config: AppConfig, change: Callable[[Any], None]
) -> AppConfig:
    """The test config with experiments.json changed."""
    _edit(configs_copy / "providers" / "experiments.json", change)
    edited = load_config(configs_copy, env_file=None)
    return edited.model_copy(update={"database": config.database})


def _enable(data: Any) -> None:
    _experiment(data)["enabled"] = True


TEST_PROMPT = {
    "description": "A prompt variant for tests.",
    "system_prompt": "Test system prompt.",
    "user_prompt": None,
}


def _add_prompt_variant(configs_copy: Path, config: AppConfig) -> AppConfig:
    """The test config with a prompt variant test_prompt on provider_check, and
    a variant of the example experiment that uses it. The repo's configs set up
    no prompt variants."""
    _edit(
        configs_copy / "agents" / "provider_check.json",
        lambda d: d["prompt_variants"].update(test_prompt=TEST_PROMPT),
    )

    def add_variant(data: Any) -> None:
        _experiment(data)["variants"].append(
            {
                "id": "test_prompt",
                "description": "Uses test_prompt.",
                "route": None,
                "settings": {},
                "prompt_variant": "test_prompt",
            }
        )

    return _config_with(configs_copy, config, add_variant)


def _calls(db: Session) -> list[AgentCall]:
    return list(db.scalars(select(AgentCall).order_by(AgentCall.id)))


# Registry and configs


def test_registry_and_agent_configs_agree(config: AppConfig) -> None:
    assert set(AGENTS) == set(config.agents.root)


def _prompts(agent: Any) -> list[str]:
    prompts = [agent.system_prompt, agent.user_prompt]
    for variant in agent.prompt_variants.values():
        prompts += [p for p in (variant.system_prompt, variant.user_prompt) if p]
    return list(prompts)


def test_prompt_templates_use_only_input_fields(config: AppConfig) -> None:
    for name, spec in AGENTS.items():
        allowed = set(spec.input_model.model_fields) | {INPUT_JSON}
        for prompt in _prompts(config.agents.root[name]):
            fields = {f.split(".")[0] for f in template_fields(prompt)}
            assert fields <= allowed, name


def _example_input(config: AppConfig, name: str) -> BaseModel:
    """The agent's call_agent example, with its input defaults filled in, as
    run_agent fills them."""
    spec = AGENTS[name]
    path = REPO_ROOT / "scripts" / "call_agent" / "examples" / f"{name}.json"
    defaults = spec.input_defaults(config) if spec.input_defaults else {}
    return spec.input_model.model_validate({**defaults, **json.loads(path.read_text())})


def test_prompts_render_with_the_example_input(config: AppConfig) -> None:
    """Every placeholder, dotted ones included, names a value of the input."""
    for name in AGENTS:
        agent = config.agents.root[name]
        agent_input = _example_input(config, name)
        for variant in [None, *agent.prompt_variants]:
            prompt = render_prompt(agent, variant, agent_input)
            assert "${" not in prompt.system + prompt.user, name


def test_json_examples_in_prompts_fit_the_output_schema(config: AppConfig) -> None:
    """A whole artifact in a prompt fits the agent's output model, and a
    single step fits a step."""
    for name, spec in AGENTS.items():
        for prompt in _prompts(config.agents.root[name]):
            for block in re.findall(r"```json\n(.*?)```", prompt, re.S):
                example = json.loads(block)
                if "title" in example:
                    spec.output_model.model_validate(example)
                else:
                    DraftStep.model_validate(example)


def test_dotted_placeholders_reach_inside_fields(config: AppConfig) -> None:
    agent = config.agents.root["provider_check"].model_copy(
        update={"user_prompt": "${rules.limits.max_steps} of ${rules.limits}"}
    )
    rendered = render_prompt(agent, None, _example_input(config, "create_artifact"))
    limits = config.artifacts.limits
    assert rendered.user == f"{limits.max_steps} of {json.dumps(limits.model_dump())}"


def test_output_models_make_strict_schemas() -> None:
    for spec in AGENTS.values():
        schema = to_strict_json_schema(spec.output_model)
        assert schema["additionalProperties"] is False
        assert set(schema["required"]) == set(spec.output_model.model_fields)


def _break_providers(configs_copy: Path, file: str, change: Any) -> None:
    _edit(configs_copy / "providers" / file, change)
    with pytest.raises(ConfigError):
        load_config(configs_copy, env_file=None)


@pytest.mark.parametrize(
    ("file", "change"),
    [
        (
            "experiments.json",
            lambda d: _experiment(d)["variants"][0].update(settings={}),
        ),
        (
            "experiments.json",
            lambda d: _experiment(d)["variants"][0].update(route="anthropic_low"),
        ),
        ("experiments.json", lambda d: _experiment(d)["variants"][0].update(route="x")),
        (
            "experiments.json",
            lambda d: _experiment(d)["variants"][0].update(prompt_variant="x"),
        ),
        (
            "experiments.json",
            lambda d: _experiment(d)["variants"][0].update(id="control"),
        ),
        ("experiments.json", lambda d: _experiment(d).update(variants=[])),
        (
            "experiments.json",
            lambda d: _experiment(d)["variants"][0].update(
                settings={"use_default_effort": False}
            ),
        ),
        (
            "experiments.json",
            lambda d: _experiment(d)["variants"][0].update(settings={"model": "x"}),
        ),
        (
            "routes.json",
            lambda d: d["routes"]["openai_low"].update(reasoning_effort="high"),
        ),
        (
            "routes.json",
            lambda d: d["routes"]["openai_low"].update(use_default_effort=False),
        ),
        ("routes.json", lambda d: d["routes"]["openai_low"].pop("default_effort")),
        ("experiments.json", lambda d: _experiment(d).update(agent="nobody")),
        (
            "experiments.json",
            lambda d: d["experiments"].extend(
                [{**_experiment(d), "enabled": True}, {**_experiment(d), "id": "b"}]
            ),
        ),
        (
            "experiments.json",
            lambda d: d["experiments"].extend(
                [
                    {**_experiment(d), "id": "a", "enabled": True},
                    {**_experiment(d), "id": "b", "enabled": True},
                ]
            ),
        ),
        ("routes.json", lambda d: d["by_effort"].update(low="anthropic_low")),
        ("routes.json", lambda d: d["by_effort"].pop("high")),
        ("routes.json", lambda d: d["routes"]["openai_low"].update(provider="x")),
        ("routes.json", lambda d: d["routes"]["openai_low"].pop("temperature")),
        ("routes.json", lambda d: d["routes"]["openai_low"].pop("max_output_tokens")),
        (
            "routes.json",
            lambda d: d["providers"]["openai"].update(api_key_secret="NO_SUCH"),
        ),
    ],
    ids=[
        "variant-changes-nothing",
        "placeholder-route",
        "unknown-route",
        "unknown-prompt-variant",
        "control-id",
        "no-variants",
        "variant-settings-no-effort",
        "variant-settings-model",
        "effort-with-default",
        "no-effort-without-default",
        "unset-default-effort",
        "unknown-agent",
        "duplicate-id",
        "two-enabled",
        "placeholder-effort",
        "missing-effort",
        "unknown-provider",
        "unset-temperature",
        "unset-token-limit",
        "unknown-secret",
    ],
)
def test_provider_config_rules_enforced(
    configs_copy: Path, file: str, change: Any
) -> None:
    _break_providers(configs_copy, file, change)


def test_empty_system_prompt_in_a_variant_is_honored(config: AppConfig) -> None:
    agent = config.agents.root["provider_check"]
    variant = PromptVariant.model_validate({**TEST_PROMPT, "system_prompt": ""})
    edited = agent.model_copy(update={"prompt_variants": {"empty": variant}})
    spec = AGENTS["provider_check"]
    prompt = render_prompt(edited, "empty", spec.input_model.model_validate(QUESTION))
    assert (prompt.system, prompt.user) == ("", "Why?")


@pytest.mark.parametrize(
    "change",
    [
        lambda d: d.update(user_prompt=""),
        lambda d: d["prompt_variants"].update(
            test_prompt={**TEST_PROMPT, "user_prompt": ""}
        ),
    ],
    ids=["agent", "variant"],
)
def test_empty_user_prompt_fails(configs_copy: Path, change: Any) -> None:
    _edit(configs_copy / "agents" / "provider_check.json", change)
    with pytest.raises(ConfigError):
        load_config(configs_copy, env_file=None)


@pytest.mark.parametrize(
    "change",
    [
        lambda d: d.update(user_prompt="Answer ${question"),
        lambda d: d.update(system_prompt="It costs $5."),
        lambda d: d["prompt_variants"].update(
            test_prompt={**TEST_PROMPT, "system_prompt": "Broken ${"}
        ),
    ],
    ids=["unclosed", "lone-dollar", "variant"],
)
def test_invalid_template_fails(configs_copy: Path, change: Any) -> None:
    _edit(configs_copy / "agents" / "provider_check.json", change)
    with pytest.raises(ConfigError, match="invalid placeholder"):
        load_config(configs_copy, env_file=None)


def test_escaped_dollar_is_a_literal(configs_copy: Path, config: AppConfig) -> None:
    _edit(
        configs_copy / "agents" / "provider_check.json",
        lambda d: d.update(system_prompt="Answers cost $$5."),
    )
    agent = load_config(configs_copy, env_file=None).agents.root["provider_check"]
    spec = AGENTS["provider_check"]
    prompt = render_prompt(agent, None, spec.input_model.model_validate(QUESTION))
    assert prompt.system == "Answers cost $5."


def test_agent_file_name_must_be_snake_case(configs_copy: Path) -> None:
    agents = configs_copy / "agents"
    (agents / "provider_check.json").rename(agents / "Bad-Name.json")
    with pytest.raises(ConfigError):
        load_config(configs_copy, env_file=None)


# Calls


def test_call_succeeds_and_is_logged(
    db: Session, config: AppConfig, fake: FakeProvider
) -> None:
    user = User(name="Ann", name_key="ann", theme="light", voice_id="x")
    db.add(user)
    db.commit()
    result = run_agent(
        db, config, {"openai": fake}, "provider_check", QUESTION, user_id=user.id
    )

    assert result.output.model_dump() == {"answer": "Because."}
    assert result.experiment is None
    route = config.providers.routes.routes["openai_low"]
    [request] = fake.requests
    assert request.model == route.model
    assert request.reasoning_effort == route.reasoning_effort
    assert request.max_output_tokens == route.max_output_tokens
    assert request.temperature == route.temperature
    assert request.user_prompt == "Why?"
    [call] = _calls(db)
    assert call.id == result.call_id
    assert call.status == AgentCallStatus.SUCCEEDED
    assert (call.agent, call.route, call.model) == (
        "provider_check",
        "openai_low",
        route.model,
    )
    assert (call.tokens_input, call.tokens_output) == (11, 3)
    assert json.loads(call.input) == QUESTION
    assert json.loads(call.model_input) == {
        "system": config.agents.root["provider_check"].system_prompt,
        "user": "Why?",
        "settings": {
            "use_default_effort": route.use_default_effort,
            "default_effort": route.default_effort,
            "reasoning_effort": route.reasoning_effort,
            "max_output_tokens": route.max_output_tokens,
            "temperature": route.temperature,
        },
    }
    assert call.output == '{"answer": "Because."}'
    assert call.error is None
    assert call.source == AgentCallSource.SERVICE
    assert call.user_id == user.id
    assert call.latency_ms >= 0


def test_invalid_output_is_logged_and_raised(
    db: Session, config: AppConfig, fake: FakeProvider
) -> None:
    fake.text = '{"reply": "no"}'
    with pytest.raises(AgentCallError) as caught:
        run_agent(db, config, {"openai": fake}, "provider_check", QUESTION)
    assert caught.value.status == AgentCallStatus.INVALID_OUTPUT
    [call] = _calls(db)
    assert call.id == caught.value.call_id
    assert call.status == AgentCallStatus.INVALID_OUTPUT
    assert call.output == '{"reply": "no"}'
    assert call.error


def test_provider_failure_is_logged_and_raised(
    db: Session, config: AppConfig, fake: FakeProvider
) -> None:
    fake.error = ProviderError("timed out")
    with pytest.raises(AgentCallError, match="timed out"):
        run_agent(db, config, {"openai": fake}, "provider_check", QUESTION)
    [call] = _calls(db)
    assert (call.status, call.error, call.output) == (
        AgentCallStatus.PROVIDER_FAILED,
        "timed out",
        None,
    )


def test_missing_key_is_a_provider_failure(
    db: Session, config: AppConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    clean = load_config(env_file=None).model_copy(update={"database": config.database})
    with pytest.raises(AgentCallError, match="OPENAI_API_KEY"):
        run_agent(db, clean, make_providers(clean), "provider_check", QUESTION)
    assert _calls(db)[0].status == AgentCallStatus.PROVIDER_FAILED


def test_unknown_agent_and_bad_input_are_not_logged(
    db: Session, config: AppConfig, fake: FakeProvider
) -> None:
    with pytest.raises(AgentNotFoundError):
        run_agent(db, config, {"openai": fake}, "nobody", QUESTION)
    with pytest.raises(ValidationError):
        run_agent(db, config, {"openai": fake}, "provider_check", {"q": 1})
    assert _calls(db) == []


# Retries and call settings


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The waits between retries, recorded instead of slept."""
    waits: list[float] = []
    monkeypatch.setattr("app.services.agents.core.time.sleep", waits.append)
    return waits


def _levels(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.levelname for r in caplog.records if r.name == "app.services.agents.core"]


def test_retryable_failure_is_retried_and_logged(
    db: Session,
    config: AppConfig,
    fake: FakeProvider,
    sleeps: list[float],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    fake.errors = [ProviderError("rate limited", retryable=True)]
    result = run_agent(db, config, {"openai": fake}, "provider_check", QUESTION)

    settings = config.providers.routes.calls
    assert result.output.model_dump() == {"answer": "Because."}
    assert len(fake.requests) == 2
    assert {r.timeout_seconds for r in fake.requests} == {
        settings.timeout_per_retry_seconds
    }
    assert sleeps == [settings.retry_delay_seconds]
    assert _levels(caplog) == [settings.failure_per_retry_log_level]
    [call] = _calls(db)
    assert call.status == AgentCallStatus.SUCCEEDED


def test_retries_run_out(
    db: Session,
    config: AppConfig,
    fake: FakeProvider,
    sleeps: list[float],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    fake.error = ProviderError("server error", retryable=True)
    with pytest.raises(AgentCallError, match="server error"):
        run_agent(db, config, {"openai": fake}, "provider_check", QUESTION)

    settings = config.providers.routes.calls
    assert len(fake.requests) == settings.max_retries + 1
    delay = settings.retry_delay_seconds
    assert sleeps == [delay * 2**retry for retry in range(settings.max_retries)]
    assert _levels(caplog) == [settings.failure_per_retry_log_level] * (
        settings.max_retries
    ) + [settings.failure_per_call_log_level]
    [call] = _calls(db)
    assert call.status == AgentCallStatus.PROVIDER_FAILED


def test_non_retryable_failure_is_not_retried(
    db: Session,
    config: AppConfig,
    fake: FakeProvider,
    sleeps: list[float],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    fake.error = ProviderError("bad key")
    with pytest.raises(AgentCallError):
        run_agent(db, config, {"openai": fake}, "provider_check", QUESTION)
    assert (len(fake.requests), sleeps) == (1, [])
    assert _levels(caplog) == [config.providers.routes.calls.failure_per_call_log_level]


def test_agent_overrides_call_settings(
    db: Session,
    config: AppConfig,
    configs_copy: Path,
    fake: FakeProvider,
    sleeps: list[float],
) -> None:
    _edit(
        configs_copy / "agents" / "provider_check.json",
        lambda d: d.update(calls={"max_retries": 0, "timeout_per_retry_seconds": 5}),
    )
    edited = load_config(configs_copy, env_file=None).model_copy(
        update={"database": config.database}
    )
    fake.error = ProviderError("rate limited", retryable=True)
    with pytest.raises(AgentCallError):
        run_agent(db, edited, {"openai": fake}, "provider_check", QUESTION)
    [request] = fake.requests
    assert request.timeout_seconds == 5
    assert sleeps == []


@pytest.mark.parametrize(
    "calls",
    [{"max_retries": -1}, {"failure_per_call_log_level": "LOUD"}, {"retries": 1}],
    ids=["negative", "unknown-level", "unknown-field"],
)
def test_bad_call_settings_override_fails(
    configs_copy: Path, calls: dict[str, Any]
) -> None:
    _edit(
        configs_copy / "agents" / "provider_check.json",
        lambda d: d.update(calls=calls),
    )
    with pytest.raises(ConfigError):
        load_config(configs_copy, env_file=None)


def _status_error(
    cls: type[openai.APIStatusError],
    status: int,
    message: str = "failed",
    body: object | None = None,
) -> Any:
    request = httpx2.Request("POST", "https://api.openai.com/v1/responses")
    response = httpx2.Response(status, request=request)
    return cls(message, response=response, body=body)


TYPED_KEY = "sk-proj-abcdEFGH1234567890wxyz"
MASKED_KEY = "sk-proj-********************wxyz"


def test_auth_error_keeps_no_part_of_the_key() -> None:
    error = _status_error(
        openai.AuthenticationError,
        401,
        f"Error code: 401 - Incorrect API key provided: {MASKED_KEY}.",
        {"code": "invalid_api_key", "message": f"Incorrect key {MASKED_KEY}"},
    )
    described = describe_error(error, TYPED_KEY)
    assert described == "AuthenticationError: HTTP 401, code invalid_api_key"


def test_other_errors_keep_their_message_without_keys() -> None:
    error = _status_error(
        openai.BadRequestError,
        400,
        f"Bad schema; key {TYPED_KEY} and {MASKED_KEY}",
        {"code": "invalid_json_schema"},
    )
    described = describe_error(error, TYPED_KEY)
    assert described == (
        "BadRequestError: HTTP 400, code invalid_json_schema: "
        "Bad schema; key [redacted] and [redacted]"
    )
    request = httpx2.Request("POST", "https://api.openai.com/v1/responses")
    lost = openai.APIConnectionError(message=f"Lost {TYPED_KEY}", request=request)
    assert describe_error(lost, TYPED_KEY) == "APIConnectionError: Lost [redacted]"


def test_openai_provider_errors_hold_no_key(config: AppConfig) -> None:
    keyed = with_api_key(config, "openai", TYPED_KEY)
    provider = OpenAIProvider(keyed, "OPENAI_API_KEY")
    error = _status_error(
        openai.AuthenticationError, 401, f"Incorrect API key provided: {TYPED_KEY}"
    )

    def fail(**_: Any) -> None:
        raise error

    client = provider._get_client()
    client.responses.create = fail  # type: ignore[method-assign,assignment]
    request = ProviderRequest(
        model="m",
        timeout_seconds=1,
        reasoning_effort=None,
        max_output_tokens=1,
        temperature=None,
        system_prompt="",
        user_prompt="x",
        output_schema=AGENTS["provider_check"].output_model,
    )
    with pytest.raises(ProviderError) as caught:
        provider.complete(request)
    assert "sk-" not in str(caught.value)
    assert not caught.value.retryable


def test_openai_draws_with_the_routes_settings(config: AppConfig) -> None:
    provider = OpenAIProvider(
        with_api_key(config, "openai", TYPED_KEY), "OPENAI_API_KEY"
    )
    routes = config.providers.routes
    agent = config.agents.root["generate_step_image"]
    route = routes.usable_image_route(agent.route_name(routes))
    assert isinstance(route, ImageRoute)
    sent: dict[str, Any] = {}
    answers = [base64.b64encode(b"drawn").decode(), None, "not base64!"]

    def edit(**params: Any) -> ImagesResponse:
        sent.update(params)
        return ImagesResponse(created=1, data=[Image(b64_json=answers.pop(0))])

    client = provider._get_client()
    client.images.edit = edit  # type: ignore[method-assign,assignment]
    request = ImageRequest(
        route=route,
        timeout_seconds=1,
        prompt="Draw",
        reference=MediaFile(b"webp", "image/webp"),
    )
    assert provider.draw(request).data == b"drawn"
    assert sent["image"] == ("reference.webp", b"webp", "image/webp")
    for field in ("model", "size", "quality", "background"):
        assert sent[field] == getattr(route, field)
    assert sent.get("output_compression") == route.output_compression
    for _ in range(2):
        with pytest.raises(ProviderError):
            provider.draw(request)


def _gemini(
    config: AppConfig, answer: Callable[[httpx2.Request], httpx2.Response]
) -> tuple[GeminiVideoProvider, VideoRequest]:
    routes = config.providers.routes
    name = config.agents.root["generate_step_video"].route_name(routes)
    route = routes.usable_image_route(name)
    assert isinstance(route, VideoRoute)
    provider = GeminiVideoProvider(
        with_api_key(config, route.provider, TYPED_KEY),
        routes.providers[route.provider],
        httpx2.MockTransport(answer),
    )
    request = VideoRequest(
        route=route,
        timeout_seconds=1,
        prompt="Squat",
        reference=MediaFile(b"webp", "image/webp"),
        starts_as_reference=True,
        seconds=4,
    )
    return provider, request


def _gemini_answer(data: str) -> dict[str, Any]:
    content = [{"type": "video", "mime_type": "video/mp4", "data": data}]
    return {
        "status": "completed",
        "steps": [{"type": "thought"}, {"type": "model_output", "content": content}],
        "usage": {"total_input_tokens": 5, "total_output_tokens": 7},
    }


def test_gemini_films_with_the_routes_settings(config: AppConfig) -> None:
    sent: list[httpx2.Request] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        data = base64.b64encode(b"filmed").decode()
        return httpx2.Response(200, json=_gemini_answer(data))

    provider, request = _gemini(config, answer)
    drawn = provider.film(request)
    assert (drawn.data, drawn.tokens_input, drawn.tokens_output) == (b"filmed", 5, 7)
    provider.film(replace(request, starts_as_reference=False))
    looped, shown = (json.loads(r.content) for r in sent)
    assert TYPED_KEY not in str(sent[0].url)
    assert looped["model"] == request.route.model
    assert looped["response_format"]["duration"] == "4s"
    assert looped["response_format"]["resolution"] == request.route.resolution
    assert looped["store"] is False
    # The first and the last frame, or only what the character looks like.
    assert [p["type"] for p in looped["input"]] == ["image", "image", "text"]
    assert [p["type"] for p in shown["input"]] == ["image", "text"]
    assert "generation_config" not in looped
    assert "generation_config" in shown


@pytest.mark.parametrize(
    ("status", "body", "retryable"),
    [
        (400, {"error": f"Bad key {TYPED_KEY}"}, False),
        (402, {"error": "No credit"}, False),
        (429, {"error": "Slow down"}, True),
        (503, {"error": "Busy"}, True),
        (200, {"status": "failed", "steps": []}, False),
        (200, _gemini_answer("not base64!"), False),
        (200, ["no object"], False),
    ],
)
def test_gemini_failures(
    config: AppConfig, status: int, body: Any, retryable: bool
) -> None:
    provider, request = _gemini(config, lambda _: httpx2.Response(status, json=body))
    with pytest.raises(ProviderError) as caught:
        provider.film(request)
    assert caught.value.retryable is retryable
    assert TYPED_KEY not in str(caught.value)


def test_gemini_timeouts_are_retryable(config: AppConfig) -> None:
    def time_out(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ReadTimeout("too slow", request=request)

    provider, request = _gemini(config, time_out)
    with pytest.raises(ProviderError) as caught:
        provider.film(request)
    assert caught.value.retryable


def test_openai_errors_marked_retryable() -> None:
    request = httpx2.Request("POST", "https://api.openai.com/v1/responses")
    retryable = [
        openai.APITimeoutError(request=request),
        openai.APIConnectionError(request=request),
        _status_error(openai.RateLimitError, 429),
        _status_error(openai.InternalServerError, 503),
        _status_error(openai.APIStatusError, 409),
    ]
    not_retryable = [
        _status_error(openai.AuthenticationError, 401),
        _status_error(openai.BadRequestError, 400),
        _status_error(openai.NotFoundError, 404),
    ]
    assert all(is_retryable(e) for e in retryable)
    assert not any(is_retryable(e) for e in not_retryable)


def test_unknown_user_is_rejected_before_the_provider_call(
    db: Session, config: AppConfig, fake: FakeProvider
) -> None:
    with pytest.raises(UnknownUserError):
        run_agent(db, config, {"openai": fake}, "provider_check", QUESTION, user_id=999)
    assert fake.requests == []
    assert _calls(db) == []


STEP = {
    "artifact_title": "Workout",
    "artifact_description": "",
    "step_text": "Squats",
}


def test_an_unknown_reference_is_rejected_before_the_provider_call(
    db: Session, config: AppConfig, fake: FakeProvider
) -> None:
    for type in ("default", "media"):
        agent_input = {**STEP, "reference": {"type": type, "id": "nope"}}
        with pytest.raises(UnknownReferenceError):
            run_agent(db, config, {"openai": fake}, "generate_step_image", agent_input)
    assert fake.drawings == []
    assert _calls(db) == []


# Experiments


def _image_experiment(route: str, **settings: Any) -> dict[str, Any]:
    return {
        "id": "draw",
        "description": "A test experiment.",
        "agent": "generate_step_image",
        "enabled": True,
        "variants": [
            {
                "id": "other",
                "description": "A test variant.",
                "route": route,
                "settings": settings,
                "prompt_variant": None,
            }
        ],
    }


def _other_image_route(data: dict[str, Any]) -> None:
    routes = data["image_routes"]
    image = next(r for r in routes.values() if r["kind"] == "image")
    routes["test_image"] = {**image, "model": "test-model"}


def test_each_variant_of_an_agent_that_draws_saves_its_image(
    db: Session, config: AppConfig, configs_copy: Path, fake: FakeProvider
) -> None:
    _edit(configs_copy / "providers" / "routes.json", _other_image_route)
    experiment = _image_experiment("test_image")
    edited = _config_with(
        configs_copy, config, lambda d: d["experiments"].append(experiment)
    )
    reference = {"type": "default", "id": config.reference_images.images[0].id}
    run_agent(
        db,
        edited,
        {"openai": fake},
        "generate_step_image",
        {**STEP, "reference": reference},
        variant_runs=VariantRuns.WAIT,
    )
    control, variant = _calls(db)
    assert variant.model == "test-model"
    assert variant.control_call_id == control.id
    drawn = [json.loads(c.output or "")["media_id"] for c in (control, variant)]
    assert set(db.scalars(select(Media.id))) == set(drawn)
    assert len(set(drawn)) == 2


def test_bad_image_routes_stop_the_service(configs_copy: Path) -> None:
    video = next(
        name
        for name, route in json.loads(
            (configs_copy / "providers" / "routes.json").read_text()
        )["image_routes"].items()
        if route["kind"] == "video"
    )
    path = configs_copy / "providers" / "experiments.json"
    original = path.read_text()
    for experiment in (
        _image_experiment(video),
        _image_experiment("openai_low"),
        {**_image_experiment(video), "agent": "create_artifact"},
    ):
        path.write_text(original)
        _break_providers(
            configs_copy,
            "experiments.json",
            lambda d, e=experiment: d["experiments"].append(e),
        )
    path.write_text(original)
    _break_providers(
        configs_copy,
        "routes.json",
        lambda d: d["image_routes"][video].update(min_seconds=99),
    )


def test_no_experiment_makes_one_call(
    db: Session, config: AppConfig, fake: FakeProvider
) -> None:
    result = run_agent(db, config, {"openai": fake}, "provider_check", QUESTION)
    assert (result.experiment, result.variants_thread) == (None, None)
    [call] = _calls(db)
    assert (call.experiment, call.variant, call.control_call_id) == (None, None, None)


def test_variants_run_after_the_control_and_are_linked(
    db: Session, config: AppConfig, configs_copy: Path, fake: FakeProvider
) -> None:
    edited = _config_with(configs_copy, config, _enable)
    edited = _add_prompt_variant(configs_copy, edited)
    result = run_agent(
        db,
        edited,
        {"openai": fake},
        "provider_check",
        QUESTION,
        variant_runs=VariantRuns.WAIT,
    )

    routes = edited.providers.routes.routes
    control_req, high_req, prompt_req = fake.requests
    assert control_req.reasoning_effort == routes["openai_low"].reasoning_effort
    assert (
        control_req.system_prompt == edited.agents.root["provider_check"].system_prompt
    )
    # high_effort changes the control's route to send high effort.
    assert (high_req.model, high_req.reasoning_effort) == (
        routes["openai_low"].model,
        "high",
    )
    assert high_req.max_output_tokens == routes["openai_low"].max_output_tokens
    assert prompt_req.system_prompt == TEST_PROMPT["system_prompt"]
    assert prompt_req.user_prompt == "Why?"

    control, high, prompted = _calls(db)
    assert result.call_id == control.id
    assert result.experiment == "provider_check_effort"
    rows = [
        (c.experiment, c.variant, c.control_call_id, c.route, c.prompt_variant)
        for c in (control, high, prompted)
    ]
    assert rows == [
        ("provider_check_effort", "control", None, "openai_low", None),
        ("provider_check_effort", "high_effort", control.id, "openai_low", None),
        (
            "provider_check_effort",
            "test_prompt",
            control.id,
            "openai_low",
            "test_prompt",
        ),
    ]
    assert {c.input for c in (control, high, prompted)} == {control.input}
    high_settings = json.loads(high.model_input)["settings"]
    assert (high_settings["use_default_effort"], high_settings["reasoning_effort"]) == (
        False,
        "high",
    )


def test_variants_run_in_the_background_by_default(
    db: Session, config: AppConfig, configs_copy: Path, fake: FakeProvider
) -> None:
    edited = _config_with(configs_copy, config, _enable)
    result = run_agent(db, edited, {"openai": fake}, "provider_check", QUESTION)
    assert result.variants_thread is not None
    result.variants_thread.join(timeout=10)
    control, high = _calls(db)
    assert (high.variant, high.control_call_id) == ("high_effort", control.id)


def test_variants_run_when_the_control_fails(
    db: Session, config: AppConfig, configs_copy: Path
) -> None:
    edited = _config_with(configs_copy, config, _enable)
    failing = FakeProvider()
    failing.error = ProviderError("down")
    with pytest.raises(AgentCallError) as caught:
        run_agent(
            db,
            edited,
            {"openai": failing},
            "provider_check",
            QUESTION,
            variant_runs=VariantRuns.WAIT,
        )
    control, high = _calls(db)
    assert caught.value.call_id == control.id
    assert high.control_call_id == control.id
    assert len(failing.requests) == 2


def test_variant_settings_change_the_variant_route(
    db: Session, config: AppConfig, configs_copy: Path, fake: FakeProvider
) -> None:
    def other_model_low_effort(data: Any) -> None:
        _experiment(data)["variants"] = [
            {
                "id": "high_model_low_effort",
                "description": "The high route's model with low effort.",
                "route": "openai_high",
                "settings": {"use_default_effort": False, "reasoning_effort": "low"},
                "prompt_variant": None,
            }
        ]

    edited = _config_with(configs_copy, config, other_model_low_effort)
    run_agent(
        db,
        edited,
        {"openai": fake},
        "provider_check",
        QUESTION,
        experiment_id="provider_check_effort",
        variant_runs=VariantRuns.WAIT,
    )
    high_route = edited.providers.routes.routes["openai_high"]
    _, variant_req = fake.requests
    assert (variant_req.model, variant_req.reasoning_effort) == (
        high_route.model,
        "low",
    )
    assert variant_req.max_output_tokens == high_route.max_output_tokens
    _, variant = _calls(db)
    assert variant.route == "openai_high"


def test_a_disabled_experiment_runs_when_named(
    db: Session, config: AppConfig, fake: FakeProvider
) -> None:
    run_agent(
        db,
        config,
        {"openai": fake},
        "provider_check",
        QUESTION,
        experiment_id="provider_check_effort",
        variant_runs=VariantRuns.WAIT,
    )
    assert [c.variant for c in _calls(db)] == ["control", "high_effort"]


def test_unknown_experiment_fails_before_any_call(
    db: Session, config: AppConfig, fake: FakeProvider
) -> None:
    with pytest.raises(AgentNotFoundError):
        run_agent(
            db,
            config,
            {"openai": fake},
            "provider_check",
            QUESTION,
            experiment_id="nope",
        )
    assert fake.requests == []


# scripts/call_agent


def test_call_agent_script(
    db: Session,
    config: AppConfig,
    fake: FakeProvider,
    capsys: pytest.CaptureFixture[str],
) -> None:
    example = REPO_ROOT / "scripts" / "call_agent" / "examples" / "provider_check.json"
    script = load_module(REPO_ROOT / "scripts" / "call_agent" / "call_agent.py")
    code = script.main(
        [
            "provider_check",
            f"@{example}",
            "--experiment",
            "provider_check_effort",
        ],
        config,
        {"openai": fake},
    )
    assert code == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["output"] == {"answer": "Because."}
    assert printed["variant"] == "control"
    assert [v["variant"] for v in printed["variants"]] == ["high_effort"]
    assert printed["variants"][0]["output"] == {"answer": "Because."}
    assert {c.source for c in _calls(db)} == {AgentCallSource.SCRIPT}

    fake.error = ProviderError("down")
    assert script.main(["provider_check", '{"question": "x"}'], config, {}) == 1
    assert script.main(["nobody", "{}"], config, {"openai": fake}) == 2
    unknown_user = ["provider_check", '{"question": "x"}', "--user-id", "999"]
    assert script.main(unknown_user, config, {"openai": fake}) == 2
    no_experiment = ["provider_check", '{"question": "x"}', "--experiment", "nope"]
    assert script.main(no_experiment, config, {"openai": fake}) == 2
    missing_file = ["provider_check", "@no/such/input.json"]
    assert script.main(missing_file, config, {"openai": fake}) == 2
    assert "Cannot read input file" in capsys.readouterr().err


def test_every_agent_has_a_call_agent_example(config: AppConfig) -> None:
    for name in AGENTS:
        _example_input(config, name)


def test_a_json_input_gets_the_agents_input_defaults(
    db: Session, config: AppConfig, fake: FakeProvider
) -> None:
    fake.texts["CreateArtifactOutput"] = json.dumps(
        {
            "title": "Yoga",
            "description": "",
            "step_kind": "timed",
            "steps": [{"text": "Rest", "seconds": 60, "reps": None, "answer": None}],
            "playlist": {"shuffle": False, "random": False, "repeat": False},
            "remake_placeholders": [],
        }
    )
    run_agent(db, config, {"openai": fake}, "create_artifact", {"prompt": "Yoga"})
    [call] = _calls(db)
    logged = json.loads(call.input)
    assert logged["context_artifacts"] == []
    assert logged["rules"]["limits"] == config.artifacts.limits.model_dump()
