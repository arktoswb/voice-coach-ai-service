import json
import re
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.core.config import REPO_ROOT, AppConfig
from app.core.errors import ApiError
from app.models import Artifact, User
from app.services.artifacts import service
from app.services.artifacts.document import (
    ArtifactContent,
    StepKind,
    build_document,
    read_document,
)
from app.services.telemetry.store import TelemetryStore
from tests.fakes import load_module


def _build(config: AppConfig, **content: Any) -> Any:
    return build_document(
        config.artifacts, ArtifactContent.model_validate(content), ai_can_read=True
    )


def _steps(config: AppConfig, steps: list[Any], kind: str | None = None) -> Any:
    built = _build(config, title="T", steps=steps, step_kind=kind)
    return built.document, built.repairs


# Steps


@pytest.mark.parametrize(
    ("raw", "kind", "steps"),
    [
        (
            ["Squats. 45 seconds", "Plank - 1 min", "Lunges: 30s"],
            StepKind.TIMED,
            [("Squats", 45), ("Plank", 60), ("Lunges", 30)],
        ),
        (
            ["1. Jumping jacks 30 reps", "- Push-ups, 1 rep", "Sit-ups 10 times"],
            StepKind.COUNTED,
            [("Jumping jacks", 30), ("Push-ups", 1), ("Sit-ups", 10)],
        ),
        (
            ["Left hand, yellow", "  Right   foot, red. "],
            StepKind.UNMEASURED,
            [("Left hand, yellow", None), ("Right foot, red", None)],
        ),
        (["Meditation. 1.5 minutes"], StepKind.TIMED, [("Meditation", 90)]),
        (["Push-ups. 3 sets"], StepKind.UNMEASURED, [("Push-ups. 3 sets", None)]),
        (
            [{"text": "Squats", "seconds": 40}, {"text": "Plank", "seconds": 60}],
            StepKind.TIMED,
            [("Squats", 40), ("Plank", 60)],
        ),
    ],
)
def test_steps_are_written_canonically(
    config: AppConfig, raw: list[Any], kind: StepKind, steps: list[Any]
) -> None:
    document, repairs = _steps(config, raw)
    assert document.step_kind is kind
    amounts = [
        (s.text, s.seconds if kind is StepKind.TIMED else s.reps)
        for s in document.steps
    ]
    assert amounts == steps
    assert repairs == []


def test_a_step_measured_the_other_way_is_dropped(config: AppConfig) -> None:
    document, repairs = _steps(
        config, ["Jumping jacks. 30 reps", "Rest. 30 seconds", "Squats. 20 reps"]
    )
    assert document.step_kind is StepKind.COUNTED
    assert [s.text for s in document.steps] == ["Jumping jacks", "Squats"]
    assert "'Rest'" in repairs[0]


def test_a_tie_goes_to_the_first_measured_step(config: AppConfig) -> None:
    document, _ = _steps(config, ["Warm up", "Squats. 45 seconds", "Jacks. 30 reps"])
    assert document.step_kind is StepKind.TIMED


def test_a_step_without_an_amount_gets_the_default(config: AppConfig) -> None:
    document, repairs = _steps(config, ["Squats", "Plank"], kind="counted")
    assert [s.reps for s in document.steps] == [
        config.artifacts.repair.default_reps
    ] * 2
    assert len(repairs) == 2


def test_unmeasured_kind_drops_amounts(config: AppConfig) -> None:
    document, repairs = _steps(config, ["Squats. 45 seconds"], kind="unmeasured")
    assert document.public()["steps"] == [{"text": "Squats"}]
    assert len(repairs) == 1


def test_malformed_steps_are_repaired_or_dropped(config: AppConfig) -> None:
    limits = config.artifacts.limits
    document, repairs = _steps(
        config,
        [
            "45 seconds",
            "   ",
            7,
            None,
            {"seconds": 5},
            {"text": "Squats", "seconds": -3, "colour": "red"},
            {"text": "Plank", "seconds": 10**9},
            {"text": "Lunge", "seconds": 12.6},
            "x" * (limits.step_text_max_length + 5) + ". 5 seconds",
        ],
    )
    assert [(s.text[:5], s.seconds) for s in document.steps] == [
        ("Squat", config.artifacts.repair.default_seconds),
        ("Plank", limits.step_max_seconds),
        ("Lunge", 13),
        ("xxxxx", 5),
    ]
    assert len(document.steps[-1].text) == limits.step_text_max_length
    # Blank text is skipped without a note; the rest are listed.
    assert len(repairs) == 10


def test_a_step_of_only_dots_is_dropped(config: AppConfig) -> None:
    document, repairs = _steps(config, ["...", {"text": ". . ."}, "Squats"])
    assert [s.text for s in document.steps] == ["Squats"]
    assert len(repairs) == 2
    with pytest.raises(ApiError) as error:
        _steps(config, ["..."])
    assert error.value.answer == config.artifacts.answers.no_steps


def test_a_step_may_have_an_answer(config: AppConfig) -> None:
    limit = config.artifacts.limits.answer_max_length
    document, repairs = _steps(
        config,
        [
            {"text": "Sine of 30 degrees?", "seconds": 20, "answer": " One  half "},
            {"text": "Cosine of 0?", "seconds": 20, "answer": ""},
            {"text": "Tangent of 45?", "seconds": 20, "answer": 1},
            {"text": "Long?", "seconds": 20, "answer": "x" * (limit + 1)},
        ],
    )
    assert [s.answer for s in document.steps] == ["One half", None, None, "x" * limit]
    assert document.public()["steps"][1] == {"text": "Cosine of 0?", "seconds": 20}
    assert len(repairs) == 2


def test_steps_over_the_limit_are_cut(config: AppConfig) -> None:
    limit = config.artifacts.limits.max_steps
    document, repairs = _steps(config, [f"Step {i}" for i in range(limit + 3)])
    assert len(document.steps) == limit
    assert repairs == [f"more than {limit} steps; the rest dropped"]


def test_no_usable_steps_or_title_is_refused(config: AppConfig) -> None:
    with pytest.raises(ApiError) as error:
        _steps(config, ["", "30 reps"])
    assert error.value.answer == config.artifacts.answers.no_steps
    with pytest.raises(ApiError) as error:
        _build(config, title="   ", steps=["A"])
    assert error.value.answer == config.artifacts.answers.title_invalid


# The rest of the document


def test_random_is_stored_without_shuffle(config: AppConfig) -> None:
    built = _build(
        config, title="T", steps=["A"], playlist={"shuffle": True, "random": True}
    )
    playlist = built.document.playlist
    assert (playlist.shuffle, playlist.random, playlist.repeat) == (False, True, False)


def test_voice_commands_are_repaired(config: AppConfig) -> None:
    built = _build(
        config,
        title="T",
        steps=["A"],
        voice_commands=[
            {"phrases": [" Give  me a HINT ", "PAUSE", ""], "reply": "Think of SOH."},
            {"phrases": ["give me a hint"], "reply": "Again"},
            {"phrases": ["answer"], "reply": "   "},
        ],
    )
    assert built.document.public()["voice_commands"] == [
        {"phrases": ["Give me a HINT"], "reply": "Think of SOH."}
    ]
    assert len(built.repairs) == 4


def test_a_dropped_command_leaves_its_phrases_free(config: AppConfig) -> None:
    limit = config.artifacts.limits.max_phrases_per_command
    cut = [f"phrase {i}" for i in range(limit)] + ["extra"]
    built = _build(
        config,
        title="T",
        steps=["A"],
        voice_commands=[
            {"phrases": ["hint"], "reply": ""},
            {"phrases": cut, "reply": "Many"},
            {"phrases": ["hint", "extra"], "reply": "Think of SOH."},
        ],
    )
    assert [c.phrases for c in built.document.voice_commands] == [
        cut[:limit],
        ["hint", "extra"],
    ]


def test_remake_placeholders_are_trimmed_and_unique(config: AppConfig) -> None:
    built = _build(
        config,
        title="T",
        steps=["A"],
        remake_placeholders=[" Make it  longer", "Make it longer", "", "Add a rest"],
    )
    assert built.document.remake_placeholders == ["Make it longer", "Add a rest"]


def test_document_holds_the_schema_version(config: AppConfig) -> None:
    document = _build(config, title="T", steps=["A"]).document
    assert document.public() == {
        "schema_version": config.artifacts.schema_version,
        "title": "T",
        "description": "",
        "step_kind": "unmeasured",
        "steps": [{"text": "A"}],
        "playlist": {"shuffle": False, "random": False, "repeat": False},
        "voice_commands": [],
        "remake_placeholders": [],
        "ai_can_read": True,
    }


# The API


def _register(client: TestClient, headers: dict[str, str], name: str) -> dict[str, str]:
    response = client.post("/users", json={"name": name}, headers=headers)
    assert response.status_code == 201, response.text
    return {**headers, "Authorization": f"Bearer {response.json()['token']}"}


YOGA: dict[str, Any] = {
    "title": "Morning yoga",
    "description": "A short flow",
    "steps": ["Mountain pose. 1 minute", "Downward dog. 45 seconds"],
}


def _create(client: TestClient, auth: dict[str, str], **changes: Any) -> Any:
    response = client.post("/artifacts", json={**YOGA, **changes}, headers=auth)
    assert response.status_code == 201, response.text
    return response.json()["artifact"]


def test_artifacts_need_login(client: TestClient, headers: dict[str, str]) -> None:
    assert client.get("/artifacts", headers=headers).status_code == 401


def test_create_list_get(
    client: TestClient, headers: dict[str, str], config: AppConfig
) -> None:
    auth = _register(client, headers, "Anna")
    assert client.get("/artifacts", headers=auth).json() == {"artifacts": []}
    first = _create(client, auth)
    second = _create(client, auth, title="Second")
    assert first["document"]["ai_can_read"] is config.artifacts.ai_can_read_default
    listed = client.get("/artifacts", headers=auth).json()["artifacts"]
    assert [a["id"] for a in listed] == [second["id"], first["id"]]
    got = client.get(f"/artifacts/{first['id']}", headers=auth).json()
    assert got == first


def test_create_refuses_unknown_fields(
    client: TestClient, headers: dict[str, str]
) -> None:
    auth = _register(client, headers, "Anna")
    for extra in ({"ai_can_read": False}, {"schema_version": 1}, {"colour": "red"}):
        response = client.post("/artifacts", json={**YOGA, **extra}, headers=auth)
        assert response.status_code == 422


def test_other_users_artifacts_are_not_found(
    client: TestClient, headers: dict[str, str], config: AppConfig
) -> None:
    anna = _register(client, headers, "Anna")
    ben = _register(client, headers, "Ben")
    artifact_id = _create(client, anna)["id"]
    code = config.artifacts.answers.not_found.code
    calls = [
        client.get(f"/artifacts/{artifact_id}", headers=ben),
        client.put(f"/artifacts/{artifact_id}", json=YOGA, headers=ben),
        client.delete(f"/artifacts/{artifact_id}", headers=ben),
        client.put(
            f"/artifacts/{artifact_id}/ai-access",
            json={"ai_can_read": False},
            headers=ben,
        ),
    ]
    for response in calls:
        assert response.status_code == 404
        assert response.json()["error"]["code"] == code
    assert client.get("/artifacts", headers=ben).json() == {"artifacts": []}


def test_events(
    client: TestClient, headers: dict[str, str], telemetry_store: TelemetryStore
) -> None:
    auth = _register(client, headers, "Anna")
    artifact_id = _create(client, auth)["id"]
    url = f"/artifacts/{artifact_id}"
    changed = {**YOGA, "steps": ["Mountain pose. 1 minute"]}
    client.put(url, json=changed, headers=auth)
    client.put(url, json=changed, headers=auth)  # no change, no event
    client.put(f"{url}/ai-access", json={"ai_can_read": False}, headers=auth)
    client.put(f"{url}/ai-access", json={"ai_can_read": False}, headers=auth)
    client.delete(url, headers=auth)
    records = telemetry_store.read()[1:]  # after user_registered
    assert [(r.event, r.data) for r in records] == [
        (
            "artifact_created",
            {"artifact_id": str(artifact_id), "origin": "manual", "step_count": 2},
        ),
        (
            "artifact_updated",
            {
                "artifact_id": str(artifact_id),
                "origin": "manual",
                "step_count_before": 2,
                "step_count_after": 1,
            },
        ),
        (
            "artifact_ai_access_changed",
            {"artifact_id": str(artifact_id), "ai_can_read": False},
        ),
        ("artifact_deleted", {"artifact_id": str(artifact_id)}),
    ]


def test_update_keeps_ai_can_read_and_created_at(
    client: TestClient, headers: dict[str, str]
) -> None:
    auth = _register(client, headers, "Anna")
    created = _create(client, auth)
    url = f"/artifacts/{created['id']}"
    client.put(f"{url}/ai-access", json={"ai_can_read": False}, headers=auth)
    response = client.put(url, json={**YOGA, "title": "Evening yoga"}, headers=auth)
    artifact = response.json()["artifact"]
    assert artifact["document"]["title"] == "Evening yoga"
    assert artifact["document"]["ai_can_read"] is False
    assert artifact["created_at"] == created["created_at"]
    assert artifact["updated_at"] > created["updated_at"]


def test_only_artifacts_with_ai_can_read_are_shown_to_agents(
    client: TestClient, headers: dict[str, str]
) -> None:
    auth = _register(client, headers, "Anna")
    open_one = _create(client, auth, title="Open")
    closed = _create(client, auth, title="Closed")
    remade = _create(client, auth, title="Being remade")
    client.put(
        f"/artifacts/{closed['id']}/ai-access",
        json={"ai_can_read": False},
        headers=auth,
    )
    factory = client.app.state.session_factory  # type: ignore[attr-defined]
    with factory() as db:
        user = db.get(User, 1)
        assert user is not None
        readable = service.ai_readable(db, user, exclude_id=remade["id"])
    assert [a.id for a, _ in readable] == [open_one["id"]]


def test_example_prompts(
    client: TestClient, headers: dict[str, str], config: AppConfig
) -> None:
    response = client.get("/content/example-prompts", headers=headers)
    assert response.status_code == 200
    ids = [p["id"] for p in response.json()["prompts"]]
    assert ids == [p.id for p in config.example_prompts.prompts]
    assert set(ids) == {
        "twister",
        "exercise_routine",
        "yoga_flow",
        "language_practice",
        "trigonometry_questions",
    }


def test_deleting_a_user_deletes_their_artifacts(
    client: TestClient, headers: dict[str, str]
) -> None:
    auth = _register(client, headers, "Anna")
    _create(client, auth)
    factory = client.app.state.session_factory  # type: ignore[attr-defined]
    with factory() as db:
        db.delete(db.get(User, 1))
        db.commit()
        assert db.query(Artifact).count() == 0


def test_integration_script(client: TestClient, config: AppConfig) -> None:
    script = load_module(REPO_ROOT / "scripts" / "integration_tests" / "artifacts.py")
    script.run(client, config)


def _with_concurrent_change(
    monkeypatch: pytest.MonkeyPatch, other: Any, times: int = 1
) -> None:
    """Make the next reads of a document inside a change run other() first, as
    if another request saved between this one's read and write. Reads made by
    other() itself run nothing."""
    left = [times]
    running = [False]

    def read(text: str) -> Any:
        document = read_document(text)
        if left[0] > 0 and not running[0]:
            left[0] -= 1
            running[0] = True
            try:
                other()
            finally:
                running[0] = False
        return document

    monkeypatch.setattr(service, "read_document", read)


def test_an_edit_does_not_undo_a_concurrent_ai_access_change(
    client: TestClient,
    headers: dict[str, str],
    config: AppConfig,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    auth = _register(client, headers, "Anna")
    artifact_id = _create(client, auth)["id"]
    factory = client.app.state.session_factory  # type: ignore[attr-defined]

    def revoke() -> None:
        with factory() as other:
            user = other.get(User, 1)
            service.set_ai_can_read(other, config, user, artifact_id, False)

    with factory() as db:
        user = db.get(User, 1)
        content = ArtifactContent.model_validate({**YOGA, "title": "Evening"})
        _with_concurrent_change(monkeypatch, revoke)
        saved = service.update(db, config, user, artifact_id, content)
    assert (saved.document.title, saved.document.ai_can_read) == ("Evening", False)
    stored = client.get(f"/artifacts/{artifact_id}", headers=auth).json()
    assert stored["document"]["ai_can_read"] is False
    assert stored["document"]["title"] == "Evening"
    clashes = [r.levelname for r in caplog.records if r.name == service.__name__]
    assert clashes == ["WARNING"]


def test_an_ai_access_change_does_not_undo_a_concurrent_edit(
    client: TestClient,
    headers: dict[str, str],
    config: AppConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    auth = _register(client, headers, "Anna")
    artifact_id = _create(client, auth)["id"]
    factory = client.app.state.session_factory  # type: ignore[attr-defined]
    content = ArtifactContent.model_validate({**YOGA, "title": "Evening"})

    def edit() -> None:
        with factory() as other:
            user = other.get(User, 1)
            service.update(other, config, user, artifact_id, content)

    with factory() as db:
        user = db.get(User, 1)
        _with_concurrent_change(monkeypatch, edit)
        service.set_ai_can_read(db, config, user, artifact_id, False)
    document = client.get(f"/artifacts/{artifact_id}", headers=auth).json()["document"]
    assert (document["title"], document["ai_can_read"]) == ("Evening", False)


def test_a_change_that_clashes_twice_answers_a_conflict(
    client: TestClient,
    headers: dict[str, str],
    config: AppConfig,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    auth = _register(client, headers, "Anna")
    artifact_id = _create(client, auth)["id"]
    factory = client.app.state.session_factory  # type: ignore[attr-defined]
    titles = iter(range(100))

    def edit() -> None:
        with factory() as other:
            user = other.get(User, 1)
            title = f"Edit {next(titles)}"
            changed = ArtifactContent.model_validate({**YOGA, "title": title})
            service.update(other, config, user, artifact_id, changed)

    _with_concurrent_change(monkeypatch, edit, times=2)
    response = client.put(
        f"/artifacts/{artifact_id}/ai-access", json={"ai_can_read": False}, headers=auth
    )
    assert response.status_code == 409
    code = config.artifacts.answers.write_conflict.code
    assert response.json()["error"]["code"] == code
    clashes = [r.levelname for r in caplog.records if r.name == service.__name__]
    assert clashes == ["WARNING", "ERROR"]


def test_schema_doc_examples_are_saved_unchanged(config: AppConfig) -> None:
    """Every full document in COACH_ARTIFACT_SCHEMA.md is what the service
    saves for its content, with no repairs."""
    doc = (REPO_ROOT / "integration_docs" / "COACH_ARTIFACT_SCHEMA.md").read_text()
    blocks = [json.loads(b) for b in re.findall(r"```json\n(.*?)```", doc, re.S)]
    documents = [b for b in blocks if isinstance(b, dict) and "schema_version" in b]
    assert len(documents) >= 5
    for document in documents:
        content = {
            k: v
            for k, v in document.items()
            if k not in ("schema_version", "ai_can_read")
        }
        built = build_document(
            config.artifacts,
            ArtifactContent.model_validate(content),
            document["ai_can_read"],
        )
        assert built.document.public() == document, document["title"]
        assert built.repairs == [], document["title"]


def test_a_deleted_artifacts_id_is_never_reused(
    client: TestClient, headers: dict[str, str]
) -> None:
    """Telemetry, analytics and running tasks keep artifact ids after the
    artifact is gone, so a new artifact never gets one back."""
    auth = _register(client, headers, "Anna")
    first = _create(client, auth)["id"]
    newest = _create(client, auth)["id"]
    client.delete(f"/artifacts/{newest}", headers=auth)
    assert _create(client, auth)["id"] not in (first, newest)
