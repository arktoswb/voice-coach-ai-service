import json
from collections import Counter
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from openai.lib._pydantic import to_strict_json_schema
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import (
    REPO_ROOT,
    AppConfig,
    ConfigError,
    PromptVariant,
    load_config,
)
from app.core.database import make_engine, make_session_factory, upgrade
from app.models import AgentCall, AgentCallSource, AgentCallStatus, User
from app.services.agents.core import (
    AgentCallError,
    AgentNotFoundError,
    ForcedVariant,
    UnknownUserError,
    assign_variant,
    run_agent,
)
from app.services.agents.providers import (
    ProviderError,
    make_providers,
)
from app.services.agents.registry import AGENTS
from app.services.agents.spec import INPUT_JSON, render_prompt, template_fields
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
        variants = _experiment(data)["variants"]
        variants[0]["share"] = 50
        variants[1]["share"] = 25
        variants.append(
            {
                "id": "test_prompt",
                "description": "Uses test_prompt.",
                "share": 25,
                "route": None,
                "prompt_variant": "test_prompt",
            }
        )

    return _config_with(configs_copy, config, add_variant)


def _calls(db: Session) -> list[AgentCall]:
    return list(db.scalars(select(AgentCall).order_by(AgentCall.id)))


# Registry and configs


def test_registry_and_agent_configs_agree(config: AppConfig) -> None:
    assert set(AGENTS) == set(config.agents.root)


def test_prompt_templates_use_only_input_fields(config: AppConfig) -> None:
    for name, spec in AGENTS.items():
        agent = config.agents.root[name]
        allowed = set(spec.input_model.model_fields) | {INPUT_JSON}
        prompts = [agent.system_prompt, agent.user_prompt]
        for variant in agent.prompt_variants.values():
            prompts += [p for p in (variant.system_prompt, variant.user_prompt) if p]
        for prompt in prompts:
            assert template_fields(prompt) <= allowed, name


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
        ("experiments.json", lambda d: _experiment(d)["variants"][0].update(share=0)),
        (
            "experiments.json",
            lambda d: _experiment(d)["variants"][1].update(route="anthropic_low"),
        ),
        ("experiments.json", lambda d: _experiment(d)["variants"][1].update(route="x")),
        (
            "experiments.json",
            lambda d: _experiment(d)["variants"][1].update(prompt_variant="x"),
        ),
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
        "shares",
        "placeholder-route",
        "unknown-route",
        "unknown-prompt-variant",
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


def test_unknown_user_is_rejected_before_the_provider_call(
    db: Session, config: AppConfig, fake: FakeProvider
) -> None:
    with pytest.raises(UnknownUserError):
        run_agent(db, config, {"openai": fake}, "provider_check", QUESTION, user_id=999)
    assert fake.requests == []
    assert _calls(db) == []


# Experiments


def test_variant_route_and_prompt_are_used(
    db: Session, config: AppConfig, configs_copy: Path, fake: FakeProvider
) -> None:
    edited = _add_prompt_variant(configs_copy, config)
    providers = {"openai": fake}
    high = run_agent(
        db,
        edited,
        providers,
        "provider_check",
        QUESTION,
        forced_variant=ForcedVariant("provider_check_effort", "high_effort"),
    )
    prompted = run_agent(
        db,
        edited,
        providers,
        "provider_check",
        QUESTION,
        forced_variant=ForcedVariant("provider_check_effort", "test_prompt"),
    )
    agent = edited.agents.root["provider_check"]
    assert high.variant == "high_effort"
    high_route = edited.providers.routes.routes["openai_high"]
    assert fake.requests[0].reasoning_effort == high_route.reasoning_effort
    assert fake.requests[0].max_output_tokens == high_route.max_output_tokens
    assert fake.requests[0].system_prompt == agent.system_prompt
    assert prompted.variant == "test_prompt"
    assert fake.requests[1].system_prompt == TEST_PROMPT["system_prompt"]
    assert fake.requests[1].user_prompt == "Why?"
    calls = _calls(db)
    assert [(c.experiment, c.variant, c.route, c.prompt_variant) for c in calls] == [
        ("provider_check_effort", "high_effort", "openai_high", None),
        ("provider_check_effort", "test_prompt", "openai_low", "test_prompt"),
    ]


def test_unknown_forced_variant_fails(
    db: Session, config: AppConfig, fake: FakeProvider
) -> None:
    with pytest.raises(AgentNotFoundError):
        run_agent(
            db,
            config,
            {"openai": fake},
            "provider_check",
            QUESTION,
            forced_variant=ForcedVariant("provider_check_effort", "nope"),
        )


def test_disabled_experiment_assigns_nothing(config: AppConfig) -> None:
    experiments = config.providers.experiments
    assert assign_variant(experiments, "provider_check", "1") is None


def test_assignment_follows_shares_and_sticks_per_user(
    configs_copy: Path, config: AppConfig
) -> None:
    experiments = _config_with(configs_copy, config, _enable).providers.experiments
    picks = {}
    for user in range(2000):
        assigned = assign_variant(experiments, "provider_check", str(user))
        assert assigned is not None
        picks[user] = assigned[1].id
    counts = Counter(picks.values())
    assert 850 < counts["control"] < 1150
    assert 850 < counts["high_effort"] < 1150
    for user in range(50):
        again = assign_variant(experiments, "provider_check", str(user))
        assert again is not None and again[1].id == picks[user]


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
            "--variant",
            "provider_check_effort:high_effort",
        ],
        config,
        {"openai": fake},
    )
    assert code == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["output"] == {"answer": "Because."}
    assert printed["variant"] == "high_effort"
    [call] = _calls(db)
    assert call.source == AgentCallSource.SCRIPT

    fake.error = ProviderError("down")
    assert script.main(["provider_check", '{"question": "x"}'], config, {}) == 1
    assert script.main(["nobody", "{}"], config, {"openai": fake}) == 2
    unknown_user = ["provider_check", '{"question": "x"}', "--user-id", "999"]
    assert script.main(unknown_user, config, {"openai": fake}) == 2


def test_every_agent_has_a_call_agent_example() -> None:
    examples = REPO_ROOT / "scripts" / "call_agent" / "examples"
    for name, spec in AGENTS.items():
        data = json.loads((examples / f"{name}.json").read_text())
        spec.input_model.model_validate(data)
