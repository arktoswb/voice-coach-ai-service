import json
import logging
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.core.config import REPO_ROOT, AppConfig, load_config
from app.main import create_app
from app.models import AgentCall, Artifact, User
from app.services.agents.providers import ProviderError
from app.services.artifacts import service
from app.services.artifacts.document import ArtifactContent
from app.services.telemetry.store import TelemetryStore
from app.services.users import service as users
from tests.fakes import FakeProvider, load_module


def _draft(title: str, steps: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    return {
        "title": title,
        "description": "",
        "step_kind": "timed",
        "steps": [
            {"seconds": None, "reps": None, "answer": None, **step} for step in steps
        ],
        "playlist": {"shuffle": False, "random": False, "repeat": False},
        "remake_placeholders": ["Make every step 30 seconds longer"],
        **extra,
    }


WORKOUT = _draft(
    "Workout",
    [{"text": "Squats", "seconds": 40}, {"text": "Plank", "seconds": 60}],
    remake_placeholders=["Make every step 30 seconds longer", "Add lunges"],
)
LONGER = _draft(
    "Workout",
    [{"text": "Squats", "seconds": 70}, {"text": "Plank", "seconds": 90}],
    new_artifact=False,
)
QUIZ = _draft(
    "Trigonometry",
    [{"text": "Sine of 30 degrees?", "seconds": 20, "answer": "One half."}],
    new_artifact=True,
)


@pytest.fixture
def fake() -> FakeProvider:
    fake = FakeProvider()
    fake.texts = {
        "CreateArtifactOutput": json.dumps(WORKOUT),
        "RemakeArtifactOutput": json.dumps(LONGER),
    }
    return fake


def _client(config: AppConfig, store: TelemetryStore, fake: FakeProvider) -> TestClient:
    return TestClient(create_app(config, store, {"openai": fake}))


@pytest.fixture
def client(
    config: AppConfig, telemetry_store: TelemetryStore, fake: FakeProvider
) -> Iterator[TestClient]:
    with _client(config, telemetry_store, fake) as client:
        yield client


def _register(client: TestClient, headers: dict[str, str], name: str) -> dict[str, str]:
    token = client.post("/users", json={"name": name}, headers=headers).json()["token"]
    return {**headers, "Authorization": f"Bearer {token}"}


def _create_by_hand(client: TestClient, auth: dict[str, str], title: str) -> int:
    body = {"title": title, "steps": ["Mountain pose. 1 minute"]}
    artifact_id: int = client.post("/artifacts", json=body, headers=auth).json()[
        "artifact"
    ]["id"]
    return artifact_id


def _wait(client: TestClient, auth: dict[str, str], task: dict[str, Any]) -> Any:
    deadline = time.monotonic() + 5
    while task["status"] == "pending":
        assert task["client_polling"] is not None
        assert time.monotonic() < deadline, "task did not finish"
        time.sleep(0.01)
        task = client.get(f"/artifact-tasks/{task['task_id']}", headers=auth).json()
    assert task["client_polling"] is None
    return task


def _start_create(client: TestClient, auth: dict[str, str], prompt: str = "Go") -> Any:
    response = client.post(
        "/artifact-tasks/create", json={"prompt": prompt}, headers=auth
    )
    assert response.status_code == 202, response.text
    return response.json()


def _start_remake(
    client: TestClient, auth: dict[str, str], artifact_id: int, prompt: str = "Longer"
) -> Any:
    body = {"artifact_id": artifact_id, "prompt": prompt}
    response = client.post("/artifact-tasks/remake", json=body, headers=auth)
    assert response.status_code == 202, response.text
    return response.json()


def _agent_input(fake: FakeProvider, index: int = -1) -> str:
    """Both messages of a request: the context is in the system prompt, the
    artifact to remake in the user prompt."""
    request = fake.requests[index]
    return request.system_prompt + "\n" + request.user_prompt


# Creating


def test_create_saves_the_agents_artifact(
    client: TestClient, headers: dict[str, str], config: AppConfig
) -> None:
    auth = _register(client, headers, "Anna")
    task = _wait(client, auth, _start_create(client, auth, "  A workout  "))
    assert task["status"] == "succeeded"
    assert task["kind"] == "create"
    assert task["prompt"] == "A workout"
    assert task["error"] is None and task["repairs"] == []
    document = task["artifact"]["document"]
    assert task["artifact_id"] is None and task["saved_as"] == "new"
    assert task["artifact"]["id"] == task["saved_artifact_id"]
    assert document["steps"] == [
        {"text": "Squats", "seconds": 40},
        {"text": "Plank", "seconds": 60},
    ]
    assert document["remake_placeholders"] == WORKOUT["remake_placeholders"]
    assert document["ai_can_read"] is config.artifacts.ai_can_read_default
    listed = client.get("/artifacts", headers=auth).json()["artifacts"]
    assert [a["id"] for a in listed] == [task["saved_artifact_id"]]


def test_agents_see_only_artifacts_with_ai_can_read_on(
    client: TestClient, headers: dict[str, str], fake: FakeProvider
) -> None:
    auth = _register(client, headers, "Anna")
    _create_by_hand(client, auth, "Open yoga")
    closed = _create_by_hand(client, auth, "Private yoga")
    client.put(
        f"/artifacts/{closed}/ai-access", json={"ai_can_read": False}, headers=auth
    )
    other = _register(client, headers, "Ben")
    _create_by_hand(client, other, "Ben's yoga")

    task = _start_create(client, auth)
    _wait(client, auth, task)
    prompt = _agent_input(fake)
    assert "Open yoga" in prompt
    assert "Private yoga" not in prompt and "Ben's yoga" not in prompt

    remade = _start_remake(client, auth, closed)
    _wait(client, auth, remade)
    prompt = _agent_input(fake)
    assert prompt.count("Private yoga") == 1  # the artifact, not its context
    assert "Open yoga" in prompt and "Ben's yoga" not in prompt


def test_context_artifacts_are_capped(
    caplog: pytest.LogCaptureFixture,
    configs_copy: Path,
    config: AppConfig,
    telemetry_store: TelemetryStore,
    headers: dict[str, str],
    fake: FakeProvider,
) -> None:
    path = configs_copy / "services" / "artifact_tasks.json"
    data = json.loads(path.read_text())
    data["context"]["max_artifacts"] = 1
    path.write_text(json.dumps(data))
    capped = load_config(configs_copy, env_file=None).model_copy(
        update={"database": config.database}
    )
    with _client(capped, telemetry_store, fake) as client:
        auth = _register(client, headers, "Anna")
        _create_by_hand(client, auth, "Older yoga")
        _create_by_hand(client, auth, "Newer yoga")
        _wait(client, auth, _start_create(client, auth))
    prompt = _agent_input(fake)
    assert "Newer yoga" in prompt and "Older yoga" not in prompt
    [record] = [r for r in caplog.records if "more than 1 artifacts" in r.getMessage()]
    level = capped.artifact_tasks.context.max_artifacts_reached_log_level
    assert record.levelname == level


def test_the_agents_answer_is_repaired(
    client: TestClient, headers: dict[str, str], fake: FakeProvider
) -> None:
    answer = _draft(
        "Workout",
        [{"text": "Squats", "seconds": 40}, {"text": "Push-ups", "reps": 10}],
    )
    fake.texts["CreateArtifactOutput"] = json.dumps(answer)
    auth = _register(client, headers, "Anna")
    task = _wait(client, auth, _start_create(client, auth))
    assert task["status"] == "succeeded"
    assert task["artifact"]["document"]["steps"] == [{"text": "Squats", "seconds": 40}]
    assert task["repairs"] == [
        "step 'Push-ups' is not timed like the artifact; dropped"
    ]


def test_an_answer_with_nothing_playable_fails_the_task(
    client: TestClient,
    headers: dict[str, str],
    fake: FakeProvider,
    config: AppConfig,
) -> None:
    fake.texts["CreateArtifactOutput"] = json.dumps(
        _draft("Workout", [{"text": "45 seconds"}])
    )
    auth = _register(client, headers, "Anna")
    task = _wait(client, auth, _start_create(client, auth))
    assert task["status"] == "failed"
    assert task["error"]["code"] == config.artifacts.answers.no_steps.code
    assert task["repairs"] == ["step 1: '45 seconds' has no text; dropped"]
    assert client.get("/artifacts", headers=auth).json()["artifacts"] == []


def test_a_failed_agent_call_fails_the_task(
    client: TestClient,
    headers: dict[str, str],
    fake: FakeProvider,
    config: AppConfig,
    telemetry_store: TelemetryStore,
) -> None:
    fake.error = ProviderError("down")
    auth = _register(client, headers, "Anna")
    task = _wait(client, auth, _start_create(client, auth))
    assert task["status"] == "failed"
    answer = config.artifact_tasks.answers.agent_failed
    assert task["error"] == {"code": answer.code, "message": answer.message}
    finished = [r for r in telemetry_store.read() if r.event == "create_finished"]
    assert finished[0].event_data["error_code"] == answer.code
    assert "agent_call_id" in finished[0].event_data


def test_create_telemetry(
    client: TestClient,
    headers: dict[str, str],
    telemetry_store: TelemetryStore,
) -> None:
    auth = _register(client, headers, "Anna")
    _create_by_hand(client, auth, "Yoga")
    task = _wait(client, auth, _start_create(client, auth, "A workout"))
    records = [r for r in telemetry_store.read() if r.event != "user_registered"]
    assert [r.event for r in records] == [
        "artifact_created",
        "create_requested",
        "artifact_created",
        "create_finished",
    ]
    _, requested, created, finished = records
    assert requested.event_data == {
        "task_id": task["task_id"],
        "prompt": "A workout",
        "context_artifact_count": 1,
    }
    assert created.event_data == {
        "artifact_id": str(task["saved_artifact_id"]),
        "title": task["artifact"]["document"]["title"],
        "origin": "ai",
        "step_count": 2,
        "task_id": task["task_id"],
    }
    assert finished.event_data["task_status"] == "succeeded"
    assert finished.event_data["artifact_id"] == str(task["saved_artifact_id"])
    assert finished.event_data["repair_count"] == 0
    assert isinstance(finished.event_data["duration_ms"], int)
    assert finished.session_id == headers["X-Session-Id"]
    with client.app.state.session_factory() as db:  # type: ignore[attr-defined]
        call = db.scalars(select(AgentCall)).one()
    assert finished.event_data["agent_call_id"] == str(call.id)
    assert (call.agent, call.user_id) == ("create_artifact", 1)


# Remaking


def test_remake_replaces_the_artifact_and_keeps_ai_can_read(
    client: TestClient,
    headers: dict[str, str],
    fake: FakeProvider,
    telemetry_store: TelemetryStore,
) -> None:
    auth = _register(client, headers, "Anna")
    created = _wait(client, auth, _start_create(client, auth))
    artifact_id = created["saved_artifact_id"]
    client.put(
        f"/artifacts/{artifact_id}/ai-access", json={"ai_can_read": False}, headers=auth
    )
    task = _wait(client, auth, _start_remake(client, auth, artifact_id))
    assert task["status"] == "succeeded"
    assert task["kind"] == "remake" and task["artifact_id"] == artifact_id
    assert (task["saved_as"], task["saved_artifact_id"]) == ("replaced", artifact_id)
    document = task["artifact"]["document"]
    assert [s["seconds"] for s in document["steps"]] == [70, 90]
    assert document["ai_can_read"] is False
    assert '"Squats"' in _agent_input(fake)  # the agent got the artifact

    events = [r for r in telemetry_store.read() if "remake" in r.event]
    assert [r.event for r in events] == ["remake_requested", "remake_finished"]
    assert events[0].event_data["artifact_id"] == str(artifact_id)
    updated = [r for r in telemetry_store.read() if r.event == "artifact_updated"]
    assert updated[0].event_data["origin"] == "ai"
    assert updated[0].event_data["task_id"] == task["task_id"]


def test_one_remake_runs_per_artifact(
    client: TestClient,
    headers: dict[str, str],
    fake: FakeProvider,
    telemetry_store: TelemetryStore,
) -> None:
    auth = _register(client, headers, "Anna")
    artifact_id = _create_by_hand(client, auth, "Yoga")
    release = threading.Event()
    fake.before_answer = lambda: release.wait(5)
    first = _start_remake(client, auth, artifact_id)
    second = _start_remake(client, auth, artifact_id, "Something else")
    release.set()
    assert second["task_id"] == first["task_id"]
    _wait(client, auth, first)
    requested = [r for r in telemetry_store.read() if r.event == "remake_requested"]
    assert len(requested) == 1
    third = _start_remake(client, auth, artifact_id)
    assert third["task_id"] != first["task_id"]
    _wait(client, auth, third)


def test_a_task_that_waits_for_a_worker_is_logged(
    client: TestClient,
    config: AppConfig,
    headers: dict[str, str],
    fake: FakeProvider,
    caplog: pytest.LogCaptureFixture,
) -> None:
    running = config.artifact_tasks.running
    limit = running.max_parallel_tasks

    def waits() -> list[logging.LogRecord]:
        return [r for r in caplog.records if "at most" in r.getMessage()]

    auth = _register(client, headers, "Anna")
    release = threading.Event()
    fake.before_answer = lambda: release.wait(5)
    try:
        tasks = [_start_create(client, auth) for _ in range(limit)]
        assert waits() == []
        tasks.append(_start_create(client, auth))
    finally:
        release.set()
    [record] = waits()
    assert tasks[-1]["task_id"] in record.getMessage()
    assert record.levelname == running.reached_max_parallel_tasks_log_level
    for task in tasks:
        _wait(client, auth, task)


def test_a_pending_task_says_when_to_poll(
    client: TestClient, config: AppConfig, headers: dict[str, str], fake: FakeProvider
) -> None:
    auth = _register(client, headers, "Anna")
    release = threading.Event()
    fake.before_answer = lambda: release.wait(5)
    task = _start_create(client, auth)
    release.set()
    assert task["status"] == "pending"
    polling = config.artifact_tasks.client_polling
    assert task["client_polling"] == {
        "interval_seconds": polling.interval_seconds,
        "give_up_after_seconds": polling.give_up_after_seconds,
    }
    _wait(client, auth, task)


def test_a_prompt_over_the_limit_is_logged(
    client: TestClient,
    config: AppConfig,
    headers: dict[str, str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    auth = _register(client, headers, "Anna")
    settings = config.artifact_tasks
    prompt = "x" * (settings.user_request.max_length + 1)
    response = client.post(
        "/artifact-tasks/create", json={"prompt": prompt}, headers=auth
    )
    assert response.status_code == settings.answers.prompt_invalid.status
    [record] = [r for r in caplog.records if "over the limit" in r.getMessage()]
    assert record.levelname == settings.user_request.max_length_reached_log_level


def _during_the_agent_call(
    fake: FakeProvider, client: TestClient, change: Callable[[Any, User], object]
) -> None:
    factory = client.app.state.session_factory  # type: ignore[attr-defined]

    def run() -> None:
        with factory() as db:
            user = db.get(User, 1)
            change(db, user)

    fake.before_answer = run


@pytest.mark.parametrize("kind", ["create", "remake"])
def test_a_user_deleted_while_the_agent_runs(
    client: TestClient,
    headers: dict[str, str],
    fake: FakeProvider,
    config: AppConfig,
    telemetry_store: TelemetryStore,
    kind: str,
) -> None:
    """The task fails as expected, not as a crash; the call is still logged."""
    auth = _register(client, headers, "Anna")
    artifact_id = _create_by_hand(client, auth, "Yoga")
    _during_the_agent_call(
        fake, client, lambda db, user: users.delete(db, config, user)
    )
    if kind == "create":
        _start_create(client, auth)
    else:
        _start_remake(client, auth, artifact_id)
    deadline = time.monotonic() + 5
    while not (
        finished := [r for r in telemetry_store.read() if r.event == f"{kind}_finished"]
    ):
        assert time.monotonic() < deadline, "task did not finish"
        time.sleep(0.01)
    assert finished[0].event_data["error_code"] == (
        config.users.answers.user_not_found.code
    )
    factory = client.app.state.session_factory  # type: ignore[attr-defined]
    with factory() as db:
        [call] = db.scalars(select(AgentCall)).all()
        assert call.user_id is None
        assert call.status == "succeeded"
        assert db.scalars(select(Artifact)).all() == []


@pytest.mark.parametrize("save", ["create", "remake_as_new"])
def test_a_user_deleted_while_the_task_saves(
    client: TestClient,
    headers: dict[str, str],
    fake: FakeProvider,
    config: AppConfig,
    telemetry_store: TelemetryStore,
    monkeypatch: pytest.MonkeyPatch,
    save: str,
) -> None:
    """The delete waits for the save, then takes the new artifact with it."""
    auth = _register(client, headers, "Anna")
    artifact_id = _create_by_hand(client, auth, "Yoga")
    fake.texts["RemakeArtifactOutput"] = json.dumps(QUIZ)
    factory = client.app.state.session_factory  # type: ignore[attr-defined]

    def delete_user() -> None:
        with factory() as db:
            users.delete(db, config, db.get_one(User, 1))

    deleting = threading.Thread(target=delete_user)
    real_save = getattr(service, save)

    def save_during_delete(*args: Any) -> Any:
        deleting.start()
        # Long enough for the delete to commit if nothing holds it back.
        deleting.join(0.3)
        return real_save(*args)

    monkeypatch.setattr(service, save, save_during_delete)
    if save == "create":
        _start_create(client, auth)
    else:
        _start_remake(client, auth, artifact_id)
    deadline = time.monotonic() + 5
    while not (
        finished := [r for r in telemetry_store.read() if r.event.endswith("_finished")]
    ):
        assert time.monotonic() < deadline, "task did not finish"
        time.sleep(0.01)
    deleting.join(5)
    assert finished[0].event_data["task_status"] == "succeeded", finished[0].event_data
    with factory() as db:
        assert db.get(User, 1) is None
        assert db.scalars(select(Artifact)).all() == []


def test_a_remake_never_undoes_an_edit_made_meanwhile(
    client: TestClient,
    headers: dict[str, str],
    fake: FakeProvider,
    config: AppConfig,
) -> None:
    auth = _register(client, headers, "Anna")
    artifact_id = _create_by_hand(client, auth, "Yoga")
    edited = ArtifactContent.model_validate(
        {"title": "Edited", "steps": ["Plank. 1 minute"]}
    )
    _during_the_agent_call(
        fake,
        client,
        lambda db, user: service.update(db, config, user, artifact_id, edited),
    )
    task = _wait(client, auth, _start_remake(client, auth, artifact_id))
    assert task["status"] == "failed"
    code = config.artifact_tasks.answers.changed_while_remaking.code
    assert task["error"]["code"] == code
    document = client.get(f"/artifacts/{artifact_id}", headers=auth).json()
    assert document["document"]["title"] == "Edited"


def test_an_ai_access_change_meanwhile_does_not_stop_a_remake(
    client: TestClient,
    headers: dict[str, str],
    fake: FakeProvider,
    config: AppConfig,
) -> None:
    auth = _register(client, headers, "Anna")
    artifact_id = _create_by_hand(client, auth, "Yoga")
    _during_the_agent_call(
        fake,
        client,
        lambda db, user: service.set_ai_can_read(db, config, user, artifact_id, False),
    )
    task = _wait(client, auth, _start_remake(client, auth, artifact_id))
    assert task["status"] == "succeeded"
    document = task["artifact"]["document"]
    assert document["title"] == "Workout" and document["ai_can_read"] is False


def test_a_remake_of_a_deleted_artifact_fails(
    client: TestClient,
    headers: dict[str, str],
    fake: FakeProvider,
    config: AppConfig,
) -> None:
    auth = _register(client, headers, "Anna")
    artifact_id = _create_by_hand(client, auth, "Yoga")
    _during_the_agent_call(
        fake, client, lambda db, user: service.delete(db, config, user, artifact_id)
    )
    task = _wait(client, auth, _start_remake(client, auth, artifact_id))
    assert task["status"] == "failed"
    assert task["error"]["code"] == config.artifacts.answers.not_found.code


# Requests and polling


def test_bad_requests(
    client: TestClient, headers: dict[str, str], config: AppConfig
) -> None:
    auth = _register(client, headers, "Anna")
    settings = config.artifact_tasks
    too_long = "x" * (settings.user_request.max_length + 1)
    for prompt in ["", "   ", too_long]:
        response = client.post(
            "/artifact-tasks/create", json={"prompt": prompt}, headers=auth
        )
        assert response.status_code == 422
        error = response.json()["error"]
        assert error["code"] == settings.answers.prompt_invalid.code
        assert error["max_length"] == settings.user_request.max_length
    other = _register(client, headers, "Ben")
    bens = _create_by_hand(client, other, "Ben's")
    body = {"artifact_id": bens, "prompt": "Longer"}
    response = client.post("/artifact-tasks/remake", json=body, headers=auth)
    assert response.status_code == 404
    assert response.json()["error"]["code"] == config.artifacts.answers.not_found.code
    response = client.post("/artifact-tasks/create", json={"prompt": "Go"})
    assert response.status_code == 400  # no version headers
    no_login = client.post(
        "/artifact-tasks/create", json={"prompt": "Go"}, headers=headers
    )
    assert no_login.status_code == 401


def test_a_task_is_only_its_users(
    client: TestClient, headers: dict[str, str], config: AppConfig
) -> None:
    auth = _register(client, headers, "Anna")
    task = _wait(client, auth, _start_create(client, auth))
    other = _register(client, headers, "Ben")
    response = client.get(f"/artifact-tasks/{task['task_id']}", headers=other)
    assert response.status_code == 404
    code = config.artifact_tasks.answers.task_not_found.code
    assert response.json()["error"]["code"] == code


def test_finished_tasks_are_forgotten(
    configs_copy: Path,
    config: AppConfig,
    telemetry_store: TelemetryStore,
    headers: dict[str, str],
    fake: FakeProvider,
) -> None:
    path = configs_copy / "services" / "artifact_tasks.json"
    data = json.loads(path.read_text())
    data["finished"]["keep_seconds"] = 0
    path.write_text(json.dumps(data))
    forgetful = load_config(configs_copy, env_file=None).model_copy(
        update={"database": config.database}
    )
    with _client(forgetful, telemetry_store, fake) as client:
        auth = _register(client, headers, "Anna")
        task = _start_create(client, auth)
        deadline = time.monotonic() + 5
        while True:
            response = client.get(f"/artifact-tasks/{task['task_id']}", headers=auth)
            if response.status_code == 404:
                break
            assert time.monotonic() < deadline
            time.sleep(0.01)
        assert len(client.get("/artifacts", headers=auth).json()["artifacts"]) == 1


def test_an_enabled_experiment_runs_its_variants(
    configs_copy: Path,
    config: AppConfig,
    telemetry_store: TelemetryStore,
    headers: dict[str, str],
    fake: FakeProvider,
) -> None:
    path = configs_copy / "providers" / "experiments.json"
    data = json.loads(path.read_text())
    for experiment in data["experiments"]:
        experiment["enabled"] = experiment["agent"] in (
            "create_artifact",
            "remake_artifact",
        )
    path.write_text(json.dumps(data))
    edited = load_config(configs_copy, env_file=None).model_copy(
        update={"database": config.database}
    )
    with _client(edited, telemetry_store, fake) as client:
        auth = _register(client, headers, "Anna")
        created = _wait(client, auth, _start_create(client, auth))
        remade = _wait(
            client, auth, _start_remake(client, auth, created["saved_artifact_id"])
        )
        assert remade["status"] == "succeeded"
        factory = client.app.state.session_factory  # type: ignore[attr-defined]
        deadline = time.monotonic() + 5
        while True:
            with factory() as db:
                calls = list(db.scalars(select(AgentCall).order_by(AgentCall.id)))
            if len(calls) == 4:
                break
            assert time.monotonic() < deadline, "variants did not run"
            time.sleep(0.01)
    by_agent = {
        agent: [(c.variant, c.route) for c in calls if c.agent == agent]
        for agent in ("create_artifact", "remake_artifact")
    }
    routes = config.providers.routes
    for agent, rows in by_agent.items():
        control = config.agents.root[agent].route_name(routes)
        assert rows == [("control", control), ("low_route", "openai_low")], agent


def test_integration_script(
    client: TestClient, config: AppConfig, fake: FakeProvider
) -> None:
    script = load_module(
        REPO_ROOT / "scripts" / "integration_tests" / "artifact_tasks.py"
    )
    script.run(client, config, interval=0.01)
    assert [r.output_schema.__name__ for r in fake.requests] == [
        "CreateArtifactOutput",
        "RemakeArtifactOutput",
    ]


# Remakes saved as new, and undo


def _remake_and_wait(
    client: TestClient, auth: dict[str, str], artifact_id: int, prompt: str = "Longer"
) -> Any:
    task = _wait(client, auth, _start_remake(client, auth, artifact_id, prompt))
    assert task["status"] == "succeeded", task
    return task


def _undo(client: TestClient, auth: dict[str, str], artifact_id: int) -> Any:
    return client.post(f"/artifacts/{artifact_id}/undo", headers=auth)


def _artifact(client: TestClient, auth: dict[str, str], artifact_id: int) -> Any:
    return client.get(f"/artifacts/{artifact_id}", headers=auth).json()


def test_a_request_that_no_longer_fits_saves_a_new_artifact(
    client: TestClient,
    headers: dict[str, str],
    fake: FakeProvider,
    config: AppConfig,
    telemetry_store: TelemetryStore,
) -> None:
    fake.texts["RemakeArtifactOutput"] = json.dumps(QUIZ)
    auth = _register(client, headers, "Anna")
    artifact_id = _create_by_hand(client, auth, "Yoga")
    before = _artifact(client, auth, artifact_id)
    edited = ArtifactContent.model_validate({"title": "Edited", "steps": ["Plank"]})
    # Not refused: the remade artifact is not written.
    _during_the_agent_call(
        fake,
        client,
        lambda db, user: service.update(db, config, user, artifact_id, edited),
    )
    task = _remake_and_wait(client, auth, artifact_id, "Trigonometry questions")
    assert task["artifact_id"] == artifact_id
    assert task["saved_as"] == "new"
    new_id = task["saved_artifact_id"]
    assert new_id != artifact_id and task["artifact"]["id"] == new_id
    assert task["artifact"]["document"]["title"] == "Trigonometry"
    assert task["artifact"]["can_undo"] is True
    kept = _artifact(client, auth, artifact_id)
    assert kept["document"]["title"] == "Edited"
    assert kept["created_at"] == before["created_at"]
    assert kept["can_undo"] is True  # the edit by hand, not the remake

    records = telemetry_store.read()
    created = [r for r in records if r.event == "artifact_created"][-1]
    assert created.event_data["artifact_id"] == str(new_id)
    assert created.event_data["origin"] == "ai"
    finished = [r for r in records if r.event == "remake_finished"][0]
    assert finished.event_data["artifact_id"] == str(artifact_id)
    assert finished.event_data["new_artifact_id"] == str(new_id)


def test_undo_puts_the_content_back_and_keeps_ai_can_read(
    client: TestClient,
    headers: dict[str, str],
    config: AppConfig,
    telemetry_store: TelemetryStore,
) -> None:
    auth = _register(client, headers, "Anna")
    artifact_id = _create_by_hand(client, auth, "Yoga")
    original = _artifact(client, auth, artifact_id)["document"]
    assert _artifact(client, auth, artifact_id)["can_undo"] is False
    task = _remake_and_wait(client, auth, artifact_id)
    client.put(
        f"/artifacts/{artifact_id}/ai-access", json={"ai_can_read": False}, headers=auth
    )
    listed = client.get("/artifacts", headers=auth).json()["artifacts"]
    assert listed[0]["can_undo"] is True

    response = _undo(client, auth, artifact_id)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["undone_origin"] == "ai"
    assert body["artifact"]["document"] == {**original, "ai_can_read": False}
    assert body["artifact"]["can_undo"] is False

    updated = telemetry_store.read()[-1]
    assert updated.event == "artifact_updated"
    assert updated.event_data["origin"] == "undo"
    assert updated.event_data["undone_origin"] == "ai"
    assert updated.event_data["task_id"] == task["task_id"]
    assert updated.event_data["title"] == original["title"]

    response = _undo(client, auth, artifact_id)
    assert response.status_code == 404
    code = config.artifacts.answers.nothing_to_undo.code
    assert response.json()["error"]["code"] == code


def test_undo_steps_back_one_remake_at_a_time(
    client: TestClient, headers: dict[str, str], fake: FakeProvider
) -> None:
    auth = _register(client, headers, "Anna")
    artifact_id = _create_by_hand(client, auth, "Yoga")
    titles = ["Yoga"]
    for title in ["First", "Second"]:
        fake.texts["RemakeArtifactOutput"] = json.dumps({**LONGER, "title": title})
        _remake_and_wait(client, auth, artifact_id)
        titles.append(title)
    while len(titles) > 1:
        titles.pop()
        response = _undo(client, auth, artifact_id)
        assert response.status_code == 200
        assert response.json()["artifact"]["document"]["title"] == titles[-1]
    assert _undo(client, auth, artifact_id).status_code == 404


def test_undo_takes_back_edits_by_hand_and_remakes_in_order(
    client: TestClient,
    headers: dict[str, str],
    telemetry_store: TelemetryStore,
) -> None:
    auth = _register(client, headers, "Anna")
    artifact_id = _create_by_hand(client, auth, "Yoga")
    assert _artifact(client, auth, artifact_id)["can_undo"] is False
    _remake_and_wait(client, auth, artifact_id)
    remade = _artifact(client, auth, artifact_id)["document"]
    same = {
        k: v for k, v in remade.items() if k not in ("schema_version", "ai_can_read")
    }
    response = client.put(f"/artifacts/{artifact_id}", json=same, headers=auth)
    edit = {"title": "Mine now", "steps": ["Plank. 1 minute"]}
    response = client.put(f"/artifacts/{artifact_id}", json=edit, headers=auth)
    assert response.json()["artifact"]["can_undo"] is True

    response = _undo(client, auth, artifact_id)
    assert response.json()["undone_origin"] == "manual"
    assert response.json()["artifact"]["document"] == remade
    undone = telemetry_store.read()[-1]
    assert undone.event == "artifact_updated"
    assert undone.event_data["undone_origin"] == "manual"
    assert "task_id" not in undone.event_data
    response = _undo(client, auth, artifact_id)
    assert response.json()["undone_origin"] == "ai"
    assert response.json()["artifact"]["document"]["title"] == "Yoga"
    assert response.json()["artifact"]["can_undo"] is False
    # The save that changed nothing was not kept.
    assert _undo(client, auth, artifact_id).status_code == 404


def test_undo_of_an_edit_on_a_remake_saved_as_new(
    client: TestClient, headers: dict[str, str], fake: FakeProvider
) -> None:
    fake.texts["RemakeArtifactOutput"] = json.dumps(QUIZ)
    auth = _register(client, headers, "Anna")
    artifact_id = _create_by_hand(client, auth, "Yoga")
    new_id = _remake_and_wait(client, auth, artifact_id)["saved_artifact_id"]
    edit = {"title": "My quiz", "steps": ["Cosine of 0?"]}
    client.put(f"/artifacts/{new_id}", json=edit, headers=auth)
    response = _undo(client, auth, new_id)
    assert response.json()["artifact"]["document"]["title"] == "Trigonometry"
    response = _undo(client, auth, new_id)
    assert response.json() == {"undone_origin": "ai", "artifact": None}


def test_undo_of_a_new_artifact_deletes_it(
    client: TestClient,
    headers: dict[str, str],
    fake: FakeProvider,
    telemetry_store: TelemetryStore,
) -> None:
    fake.texts["RemakeArtifactOutput"] = json.dumps(QUIZ)
    auth = _register(client, headers, "Anna")
    artifact_id = _create_by_hand(client, auth, "Yoga")
    task = _remake_and_wait(client, auth, artifact_id)
    new_id = task["saved_artifact_id"]
    response = _undo(client, auth, new_id)
    assert response.status_code == 200
    assert response.json() == {"undone_origin": "ai", "artifact": None}
    ids = [a["id"] for a in client.get("/artifacts", headers=auth).json()["artifacts"]]
    assert ids == [artifact_id]
    deleted = telemetry_store.read()[-1]
    assert deleted.event == "artifact_deleted"
    assert deleted.event_data == {
        "artifact_id": str(new_id),
        "title": QUIZ["title"],
        "origin": "undo",
        "undone_origin": "ai",
        "task_id": task["task_id"],
    }
    assert _undo(client, auth, artifact_id).status_code == 404


def test_undo_keeps_only_the_newest_changes(
    configs_copy: Path,
    config: AppConfig,
    telemetry_store: TelemetryStore,
    headers: dict[str, str],
    fake: FakeProvider,
) -> None:
    path = configs_copy / "services" / "artifacts.json"
    data = json.loads(path.read_text())
    data["undo"]["steps"] = 1
    path.write_text(json.dumps(data))
    edited = load_config(configs_copy, env_file=None).model_copy(
        update={"database": config.database}
    )
    with _client(edited, telemetry_store, fake) as client:
        auth = _register(client, headers, "Anna")
        artifact_id = _create_by_hand(client, auth, "Yoga")
        for title in ["First", "Second"]:
            fake.texts["RemakeArtifactOutput"] = json.dumps({**LONGER, "title": title})
            _remake_and_wait(client, auth, artifact_id)
        response = _undo(client, auth, artifact_id)
        assert response.json()["artifact"]["document"]["title"] == "First"
        assert _undo(client, auth, artifact_id).status_code == 404


def test_undo_needs_the_users_own_changed_artifact(
    client: TestClient, headers: dict[str, str], config: AppConfig
) -> None:
    auth = _register(client, headers, "Anna")
    never_remade = _create_by_hand(client, auth, "Yoga")
    response = _undo(client, auth, never_remade)
    code = config.artifacts.answers.nothing_to_undo.code
    assert (response.status_code, response.json()["error"]["code"]) == (404, code)
    _remake_and_wait(client, auth, never_remade)
    other = _register(client, headers, "Ben")
    response = _undo(client, other, never_remade)
    not_found = config.artifacts.answers.not_found.code
    assert (response.status_code, response.json()["error"]["code"]) == (404, not_found)


def test_a_task_that_ends_while_answered_is_answered_consistently(
    client: TestClient, headers: dict[str, str], config: AppConfig
) -> None:
    """The worker can end a task while a poll builds its answer. The answer
    shows one status, with what goes with it."""
    from app.routers.artifact_tasks import _response
    from app.services.artifacts.tasks import ArtifactTask, TaskKind, TaskStatus

    auth = _register(client, headers, "Anna")
    task = _wait(client, auth, _start_create(client, auth))

    class EndsOnSecondRead(ArtifactTask):
        reads = 0

        @property
        def status(self) -> TaskStatus:
            self.reads += 1
            return TaskStatus.PENDING if self.reads == 1 else TaskStatus.SUCCEEDED

        @status.setter
        def status(self, value: TaskStatus) -> None:
            pass

    racing = EndsOnSecondRead(
        id="t_race",
        kind=TaskKind.CREATE,
        user_id=1,
        prompt="Go",
        context_artifact_count=0,
        artifact_id=None,
        saved_artifact_id=task["saved_artifact_id"],
    )
    factory = client.app.state.session_factory  # type: ignore[attr-defined]
    with factory() as db:
        answer = _response(config, db, db.get(User, 1), racing)
    assert answer.status is TaskStatus.PENDING
    assert answer.saved_artifact_id is None and answer.artifact is None
    assert answer.client_polling is not None


def test_integration_script_takes_a_task_that_ended_at_once() -> None:
    script = load_module(
        REPO_ROOT / "scripts" / "integration_tests" / "artifact_tasks.py"
    )
    ended = {"task_id": "t_1", "status": "succeeded", "client_polling": None}
    # It is not polled, so no client is needed.
    assert script.poll(None, {}, ended, 0) == ended
