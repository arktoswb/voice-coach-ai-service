from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.core.config import REPO_ROOT, AppConfig
from app.core.database import make_engine, make_session_factory
from app.models import AgentCall, AgentCallSource
from app.services.agents.providers import ProviderError, Providers
from tests.fakes import FakeProvider, load_module

QUESTION = {"question": "Why?"}


@pytest.fixture
def fake() -> FakeProvider:
    return FakeProvider()


@pytest.fixture
def seen() -> list[AppConfig]:
    """The config each call's providers were made from."""
    return []


@pytest.fixture
def tool(
    config: AppConfig, fake: FakeProvider, seen: list[AppConfig]
) -> Iterator[TestClient]:
    server = load_module(REPO_ROOT / "web_tools" / "call_agent" / "server.py")

    def providers_for(call_config: AppConfig) -> Providers:
        seen.append(call_config)
        return {"openai": fake}

    with TestClient(server.create_tool_app(config, providers_for)) as client:
        yield client


def _calls(config: AppConfig) -> list[AgentCall]:
    engine = make_engine(config.database.resolved_url)
    with make_session_factory(engine)() as db:
        calls = list(db.scalars(select(AgentCall).order_by(AgentCall.id)))
    engine.dispose()
    return calls


def _call(tool: TestClient, **body: Any) -> Any:
    return tool.post("/api/call", json={"agent": "provider_check", **body})


def test_page_is_served(tool: TestClient) -> None:
    response = tool.get("/")
    assert response.status_code == 200
    assert "Call agent" in response.text


def test_agents_lists_agents_providers_and_examples(
    tool: TestClient, config: AppConfig
) -> None:
    body = tool.get("/api/agents").json()
    agent = body["agents"]["provider_check"]
    assert agent["effort"] == config.agents.root["provider_check"].effort
    [experiment] = agent["experiments"]
    assert experiment == {
        "id": "provider_check_effort",
        "enabled": False,
        "variants": ["high_effort"],
    }
    assert "question" in agent["input_schema"]["properties"]
    [example] = body["examples"]["provider_check"]
    assert example["input"]["question"]
    [provider] = body["providers"]
    assert provider["name"] == "openai"
    assert provider["secret"] == "OPENAI_API_KEY"


def test_call_succeeds_and_is_logged(tool: TestClient, config: AppConfig) -> None:
    response = _call(tool, input=QUESTION, experiment="provider_check_effort")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "succeeded"
    assert body["output"] == {"answer": "Because."}
    assert body["variant"] == "control"
    assert [v["variant"] for v in body["variants"]] == ["high_effort"]
    assert body["model_input"]["user"] == "Why?"
    assert body["model_input"]["settings"]["max_output_tokens"] > 0
    control, variant = _calls(config)
    assert control.id == body["call_id"]
    assert variant.control_call_id == control.id
    assert {control.source, variant.source} == {AgentCallSource.SCRIPT}


def test_typed_key_is_used_for_the_call(
    tool: TestClient, seen: list[AppConfig]
) -> None:
    _call(tool, input=QUESTION, api_keys={"openai": " sk-typed "})
    _call(tool, input=QUESTION, api_keys={"openai": ""})
    typed, blank = seen
    assert typed.secrets.require("OPENAI_API_KEY") == "sk-typed"
    assert blank.secrets.OPENAI_API_KEY is None


def test_failed_call_answers_with_the_logged_error(
    tool: TestClient, fake: FakeProvider
) -> None:
    fake.error = ProviderError("down")
    body = _call(tool, input=QUESTION).json()
    assert (body["status"], body["error"]) == ("provider_failed", "down")


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ({"agent": "nobody", "input": {}}, 404),
        ({"input": {"q": 1}}, 422),
        ({"input": QUESTION, "experiment": "nope"}, 404),
        ({"input": QUESTION, "api_keys": {"anthropic": "k"}}, 422),
        ({"input": QUESTION, "user_id": 999}, 422),
    ],
    ids=["agent", "input", "experiment", "provider-key", "user"],
)
def test_bad_requests(tool: TestClient, body: dict[str, Any], status: int) -> None:
    assert _call(tool, **body).status_code == status


def test_migrates_once_at_startup_not_per_call(
    config: AppConfig, fake: FakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = load_module(REPO_ROOT / "web_tools" / "call_agent" / "server.py")
    migrations: list[object] = []
    real_upgrade = server.upgrade

    def counting_upgrade(engine: object) -> None:
        migrations.append(engine)
        real_upgrade(engine)

    monkeypatch.setattr(server, "upgrade", counting_upgrade)
    app = server.create_tool_app(config, lambda _: {"openai": fake})
    with TestClient(app) as tool:
        assert len(migrations) == 1
        for _ in range(2):
            assert _call(tool, input=QUESTION).json()["status"] == "succeeded"
    assert len(migrations) == 1
    assert len(_calls(config)) == 2


def test_prompt_examples(tool: TestClient, config: AppConfig) -> None:
    examples = tool.get("/api/agents").json()["examples"]
    create = examples["create_artifact"]
    prompts = [p.prompt for p in config.example_prompts.prompts]
    assert [e["input"]["prompt"] for e in create[1:]] == prompts
    assert all(e["input"]["rules"] == create[0]["input"]["rules"] for e in create)
    remake = examples["remake_artifact"]
    placeholders = remake[0]["input"]["artifact"]["remake_placeholders"]
    assert [e["input"]["prompt"] for e in remake[1:]] == placeholders
    for agent, listed in examples.items():
        for example in listed:
            response = _call(tool, agent=agent, input=example["input"])
            assert response.status_code == 200, (agent, example["label"])
