import json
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
        return {"openai": fake, "gemini_video": fake}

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
    assert response.headers["cache-control"] == "no-store"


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
    provider = next(p for p in body["providers"] if p["name"] == "openai")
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
    remake = examples["remake_artifact"]
    placeholders = remake[0]["input"]["artifact"]["remake_placeholders"]
    assert [e["input"]["prompt"] for e in remake[1:]] == placeholders
    for agent, listed in examples.items():
        for example in listed:
            response = _call(tool, agent=agent, input=example["input"])
            assert response.status_code == 200, (agent, example["label"])


# Context and rules, set apart from the input box

CREATE = {"prompt": "A short workout"}


def _create_call(tool: TestClient, **body: Any) -> Any:
    return tool.post(
        "/api/call", json={"agent": "create_artifact", "input": CREATE, **body}
    )


def _logged_input(config: AppConfig) -> Any:
    return json.loads(_calls(config)[-1].input)


@pytest.fixture
def artifact_fake(fake: FakeProvider) -> FakeProvider:
    fake.texts["CreateArtifactOutput"] = json.dumps(
        {
            "title": "Workout",
            "description": "",
            "step_kind": "counted",
            "steps": [{"text": "Squats", "seconds": None, "reps": 10, "answer": None}],
            "playlist": {"shuffle": False, "random": False, "repeat": False},
            "remake_placeholders": [],
        }
    )
    return fake


def test_set_apart_fields_are_listed_apart_from_examples(
    tool: TestClient, config: AppConfig
) -> None:
    body = tool.get("/api/agents").json()
    set_apart = body["set_apart"]
    assert set_apart["provider_check"] == {}
    rules = config.artifacts.limits.model_dump()
    for agent in ("create_artifact", "remake_artifact"):
        assert set_apart[agent]["rules"]["limits"] == rules
        assert set_apart[agent]["context_artifacts"]
        for example in body["examples"][agent]:
            assert "context_artifacts" not in example["input"]
            assert "rules" not in example["input"]


def test_context_is_empty_json_or_a_users(
    tool: TestClient,
    client: TestClient,
    headers: dict[str, str],
    config: AppConfig,
    artifact_fake: FakeProvider,
) -> None:
    assert _create_call(tool, context={"source": "empty"}).status_code == 200
    assert _logged_input(config)["context_artifacts"] == []

    listed = tool.get("/api/agents").json()["set_apart"]["create_artifact"]
    artifacts = listed["context_artifacts"]
    body = {"source": "json", "artifacts": artifacts}
    assert _create_call(tool, context=body).status_code == 200
    assert _logged_input(config)["context_artifacts"] == artifacts

    token = client.post("/users", json={"name": "Anna"}, headers=headers).json()
    auth = {**headers, "Authorization": f"Bearer {token['token']}"}
    for title, readable in (("Hidden yoga", False), ("Morning yoga", True)):
        created = client.post(
            "/artifacts", json={"title": title, "steps": ["Rest"]}, headers=auth
        ).json()["artifact"]
        client.put(
            f"/artifacts/{created['id']}/ai-access",
            json={"ai_can_read": readable},
            headers=auth,
        )
    user_id = token["user"]["id"]
    body = {"source": "user", "user_id": user_id}
    assert _create_call(tool, context=body).status_code == 200
    titles = [a["title"] for a in _logged_input(config)["context_artifacts"]]
    assert titles == ["Morning yoga"]


def test_rules_come_from_config_unless_overridden(
    tool: TestClient, config: AppConfig, artifact_fake: FakeProvider
) -> None:
    assert _create_call(tool).status_code == 200
    configured = _logged_input(config)["rules"]
    assert configured["limits"] == config.artifacts.limits.model_dump()
    overridden = {"limits": {**configured["limits"], "max_steps": 3}}
    assert _create_call(tool, rules=overridden).status_code == 200
    assert _logged_input(config)["rules"] == overridden


@pytest.mark.parametrize(
    "body",
    [
        {"agent": "provider_check", "input": QUESTION, "context": {}},
        {"agent": "provider_check", "input": QUESTION, "rules": {}},
        {"agent": "create_artifact", "input": CREATE, "context": {"source": "user"}},
        {
            "agent": "create_artifact",
            "input": CREATE,
            "context": {"source": "user", "user_id": 999},
        },
    ],
    ids=["no-context-field", "no-rules-field", "no-user-id", "unknown-user"],
)
def test_bad_context_or_rules(tool: TestClient, body: dict[str, Any]) -> None:
    assert tool.post("/api/call", json=body).status_code == 422


def test_drawings_and_references_are_shown(tool: TestClient, config: AppConfig) -> None:
    offered = tool.get("/api/references").json()["references"]
    assert [r["id"] for r in offered] == [i.id for i in config.reference_images.images]
    assert tool.get("/api/agents").json()["agents"]["generate_step_video"]["draws"]
    agent_input: dict[str, Any] = {
        "artifact_title": "Workout",
        "artifact_description": "",
        "step_text": "Squats",
        "reference": {"type": "default", "id": offered[0]["id"]},
    }
    body = {"agent": "generate_step_video", "input": agent_input}
    media_id = tool.post("/api/call", json=body).json()["output"]["media_id"]
    drawn = tool.get(f"/api/media/{media_id}")
    assert drawn.headers["content-type"] == "video/mp4"
    newest = tool.get("/api/references").json()["references"][-1]
    assert newest["id"] == media_id
    for one in (offered[0], newest):
        still = tool.get(f"/api/references/{one['type']}/{one['id']}")
        assert still.headers["content-type"] == "image/webp"
    assert tool.get("/api/media/nope").status_code == 404
    assert tool.get("/api/references/media/nope").status_code == 404
    agent_input["reference"]["id"] = "nope"
    assert tool.post("/api/call", json=body).status_code == 422
