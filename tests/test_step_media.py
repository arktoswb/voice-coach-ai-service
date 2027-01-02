import json
import logging
import threading
import time
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy import update as sa_update
from sqlalchemy.orm import Session

from app.core.config import REPO_ROOT, AppConfig, MediaKind
from app.core.database import make_engine, make_session_factory, utc_now
from app.main import create_app
from app.models import AgentCall, Media, User
from app.services.agents.providers import ProviderError, VideoRequest
from app.services.artifacts import service as artifacts
from app.services.artifacts.document import ArtifactContent
from app.services.media import store
from app.services.media.files import InvalidMediaError
from app.services.media.store import (
    add_media,
    delete_unused,
    read_media,
)
from app.services.telemetry.store import TelemetryStore
from app.services.users import service as users
from tests.fakes import FakeProvider, image_bytes, load_module

STEPS = ["Squats", "Plank", "Lunges", "Rest"]


@pytest.fixture
def fake() -> FakeProvider:
    return FakeProvider()


@pytest.fixture
def client(
    config: AppConfig, telemetry_store: TelemetryStore, fake: FakeProvider
) -> Iterator[TestClient]:
    app = create_app(config, telemetry_store, {"openai": fake, "gemini_video": fake})
    with TestClient(app) as client:
        yield client


@pytest.fixture
def db(client: TestClient, config: AppConfig) -> Iterator[Session]:
    engine = make_engine(config.database.resolved_url)
    with make_session_factory(engine)() as session:
        yield session
    engine.dispose()


def _register(client: TestClient, headers: dict[str, str], name: str) -> dict[str, str]:
    token = client.post("/users", json={"name": name}, headers=headers).json()["token"]
    return {**headers, "Authorization": f"Bearer {token}"}


@pytest.fixture
def auth(client: TestClient, headers: dict[str, str]) -> dict[str, str]:
    return _register(client, headers, "Anna")


def _create(client: TestClient, auth: dict[str, str], steps: list[Any]) -> int:
    body = {"title": "Workout", "steps": steps}
    response = client.post("/artifacts", json=body, headers=auth)
    assert response.status_code == 201, response.text
    artifact_id: int = response.json()["artifact"]["id"]
    return artifact_id


def _steps(client: TestClient, auth: dict[str, str], artifact_id: int) -> Any:
    artifact = client.get(f"/artifacts/{artifact_id}", headers=auth).json()
    return artifact["document"]["steps"]


def _save(
    client: TestClient, auth: dict[str, str], artifact_id: int, steps: list[Any]
) -> Any:
    response = client.put(
        f"/artifacts/{artifact_id}",
        json={"title": "Workout", "steps": steps},
        headers=auth,
    )
    assert response.status_code == 200, response.text
    return response.json()


def _start(
    client: TestClient,
    auth: dict[str, str],
    artifact_id: int,
    index: int,
    text: str,
    **body: Any,
) -> Any:
    return client.post(
        "/step-media-tasks",
        json={
            "artifact_id": artifact_id,
            "step_index": index,
            "step_text": text,
            "kind": "image",
            **body,
        },
        headers=auth,
    )


def _wait(client: TestClient, auth: dict[str, str], task: dict[str, Any]) -> Any:
    deadline = time.monotonic() + 5
    while task["status"] == "pending":
        assert task["client_polling"] is not None
        assert time.monotonic() < deadline, "task did not finish"
        time.sleep(0.01)
        task = client.get(f"/step-media-tasks/{task['task_id']}", headers=auth).json()
    assert task["client_polling"] is None
    return task


def _draw(
    client: TestClient,
    auth: dict[str, str],
    artifact_id: int,
    index: int,
    text: str,
    **body: Any,
) -> Any:
    response = _start(client, auth, artifact_id, index, text, **body)
    assert response.status_code == 202, response.text
    return _wait(client, auth, response.json())


def _references(
    client: TestClient, auth: dict[str, str], artifact_id: int, index: int
) -> Any:
    path = f"/artifacts/{artifact_id}/steps/{index}/references"
    return client.get(path, headers=auth).json()["references"]


@pytest.mark.parametrize("kind", ["image", "video"])
def test_a_drawing_is_put_on_its_step_only(
    client: TestClient, auth: dict[str, str], fake: FakeProvider, kind: str
) -> None:
    artifact_id = _create(client, auth, STEPS)
    task = _draw(client, auth, artifact_id, 1, "Plank", kind=kind)
    assert (task["status"], task["error"]) == ("succeeded", None)
    assert task["media"]["kind"] == kind
    assert task["saved_step_index"] == 1
    steps = _steps(client, auth, artifact_id)
    assert [s.get("media") for s in steps] == [None, task["media"], None, None]
    assert task["artifact"]["document"]["steps"] == steps
    [drawing] = fake.drawings
    assert drawing.route.kind == kind
    assert "Plank" in drawing.prompt


def test_images_load_without_login_or_version(
    client: TestClient, auth: dict[str, str], config: AppConfig
) -> None:
    artifact_id = _create(client, auth, STEPS)
    task = _draw(client, auth, artifact_id, 0, "Squats", kind="video")
    path = f"/media/{task['media']['id']}"
    video = client.get(path)
    assert video.status_code == 200
    assert video.headers["content-type"] == "video/mp4"
    assert video.headers["cache-control"] == config.step_media.serving.cache_control
    still = client.get(f"{path}/still")
    assert still.headers["content-type"] == "image/webp"
    for missing in ("/media/m_nope", "/media/m_nope/still", "/reference-images/nope"):
        response = client.get(missing)
        assert response.status_code == 404
        code = response.json()["error"]["code"]
        assert code == config.step_media.answers.not_found.code
    for image in config.reference_images.images:
        response = client.get(f"/reference-images/{image.id}")
        assert response.headers["content-type"] == config.reference_images.content_type


def test_a_video_loads_in_parts(client: TestClient, auth: dict[str, str]) -> None:
    artifact_id = _create(client, auth, STEPS)
    task = _draw(client, auth, artifact_id, 0, "Squats", kind="video")
    path = f"/media/{task['media']['id']}"
    data = client.get(path).content
    size = len(data)
    for asked, start, end in [
        ("bytes=0-1", 0, 2),
        ("bytes=5-", 5, size),
        ("bytes=-3", size - 3, size),
        (f"bytes=1-{size + 9}", 1, size),
    ]:
        part = client.get(path, headers={"Range": asked})
        assert (part.status_code, part.content) == (206, data[start:end]), asked
        assert part.headers["content-range"] == f"bytes {start}-{end - 1}/{size}"
    beyond = client.get(path, headers={"Range": f"bytes={size}-"})
    assert beyond.status_code == 416
    for ignored in ("bytes=-", "bytes=3-1", "bytes=0-1,4-5", "lines=1-2"):
        whole = client.get(path, headers={"Range": ignored})
        assert (whole.status_code, whole.content) == (200, data), ignored


def test_a_video_is_drawn_from_the_step_and_its_reference(
    client: TestClient, auth: dict[str, str], config: AppConfig, fake: FakeProvider
) -> None:
    artifact_id = _create(client, auth, STEPS)
    _draw(client, auth, artifact_id, 0, "Squats", kind="video")
    clip = _draw(client, auth, artifact_id, 1, "Plank", kind="video")
    # No other agent is asked first.
    assert fake.requests == []
    first, second = fake.drawings
    assert isinstance(first, VideoRequest)
    assert "Squats" in first.prompt
    images = config.reference_images
    sent = {images.path(image).read_bytes() for image in images.images}
    assert first.reference.data in sent
    # An earlier clip is sent as its first frame.
    assert clip["status"] == "succeeded"
    assert second.reference.content_type == "image/webp"
    assert second.reference.data not in sent


def test_references_are_offered_closest_first_then_by_theme(
    client: TestClient, auth: dict[str, str], config: AppConfig
) -> None:
    theme = config.users.settings.themes[-1]
    client.patch("/users/me/settings", json={"theme": theme}, headers=auth)
    other = _create(client, auth, ["Yoga"])
    artifact_id = _create(client, auth, STEPS)
    offered = _references(client, auth, artifact_id, 2)
    expected = [i.id for i in config.reference_images.for_theme(theme)]
    assert [o["reference"]["id"] for o in offered] == expected
    assert offered[0]["theme"] == theme

    far = _draw(client, auth, artifact_id, 0, "Squats", kind="video")["media"]["id"]
    near = _draw(client, auth, artifact_id, 3, "Rest")["media"]["id"]
    elsewhere = _draw(client, auth, other, 0, "Yoga")["media"]["id"]
    offered = _references(client, auth, artifact_id, 2)
    assert [o["reference"]["id"] for o in offered] == [near, far, elsewhere, *expected]
    assert [o["source"] for o in offered[:4]] == [
        "this_artifact",
        "this_artifact",
        "other_artifact",
        "default",
    ]
    for one in offered:
        still = client.get(one["still_url"])
        assert still.headers["content-type"] == "image/webp"


def test_the_first_reference_is_used_unless_one_is_chosen(
    client: TestClient, auth: dict[str, str], config: AppConfig, fake: FakeProvider
) -> None:
    artifact_id = _create(client, auth, STEPS)
    task = _draw(client, auth, artifact_id, 0, "Squats", kind="video")
    first = config.reference_images.for_theme(config.users.settings.default_theme)[0]
    assert task["reference"]["reference"] == {"type": "default", "id": first.id}

    # The video of the step next to it, by its first frame.
    task = _draw(client, auth, artifact_id, 1, "Plank")
    assert task["reference"]["source"] == "this_artifact"
    still = client.get(task["reference"]["still_url"]).content
    assert fake.drawings[-1].reference.data == still
    assert fake.drawings[-1].reference.content_type == "image/webp"

    images = config.reference_images
    last = images.images[-1]
    chosen = {"type": "default", "id": last.id}
    task = _draw(client, auth, artifact_id, 2, "Lunges", reference=chosen)
    assert task["reference"]["reference"] == chosen
    assert fake.drawings[-1].reference.data == images.path(last).read_bytes()


def test_requests_that_name_what_is_not_there_are_refused(
    client: TestClient, headers: dict[str, str], auth: dict[str, str], config: AppConfig
) -> None:
    answers = config.step_media.answers
    artifact_id = _create(client, auth, STEPS)
    media = _draw(client, auth, artifact_id, 0, "Squats")["media"]
    ben = _register(client, headers, "Ben")
    bens = _create(client, ben, ["Yoga"])
    not_bens = {"type": "media", "id": media["id"]}
    for response, answer in [
        (_start(client, ben, artifact_id, 0, "Squats"), None),
        (_start(client, auth, artifact_id, 0, "Plank"), answers.step_not_found),
        (_start(client, auth, artifact_id, 99, "Plank"), answers.step_not_found),
        (_start(client, auth, artifact_id, -1, "Rest"), answers.step_not_found),
        (
            _start(client, ben, bens, 0, "Yoga", reference=not_bens),
            answers.reference_not_found,
        ),
    ]:
        answer = answer or config.artifacts.answers.not_found
        assert response.status_code == answer.status
        assert response.json()["error"]["code"] == answer.code
    task = _draw(client, auth, artifact_id, 0, "Squats")
    response = client.get(f"/step-media-tasks/{task['task_id']}", headers=ben)
    assert response.json()["error"]["code"] == answers.task_not_found.code


def test_a_failed_drawing_changes_nothing(
    client: TestClient, auth: dict[str, str], config: AppConfig, fake: FakeProvider
) -> None:
    artifact_id = _create(client, auth, STEPS)
    code = config.step_media.answers.agent_failed.code
    fake.error = ProviderError("blocked")
    task = _draw(client, auth, artifact_id, 0, "Squats")
    assert (task["status"], task["error"]["code"]) == ("failed", code)
    fake.error, fake.image = None, b"not an image"
    task = _draw(client, auth, artifact_id, 0, "Squats")
    assert (task["status"], task["error"]["code"]) == ("failed", code)
    assert all("media" not in s for s in _steps(client, auth, artifact_id))


def test_a_step_that_moved_is_not_drawn_twice(
    client: TestClient, auth: dict[str, str], fake: FakeProvider
) -> None:
    artifact_id = _create(client, auth, ["Squats", "Plank", "Squats"])
    release = threading.Event()
    fake.before_answer = lambda: release.wait(5)
    try:
        first = _start(client, auth, artifact_id, 0, "Squats").json()
        # Another step with the same text is drawn on its own.
        other = _start(client, auth, artifact_id, 2, "Squats").json()
        assert other["task_id"] != first["task_id"]
        # Both move one down.
        _save(client, auth, artifact_id, ["Rest", "Squats", "Plank", "Squats"])
        again = _start(client, auth, artifact_id, 1, "Squats").json()
        assert again["task_id"] == first["task_id"]
        again = _start(client, auth, artifact_id, 3, "Squats").json()
        assert again["task_id"] == other["task_id"]
    finally:
        release.set()
    assert _wait(client, auth, first)["saved_step_index"] == 1
    assert _wait(client, auth, other)["saved_step_index"] == 3
    assert len(fake.drawings) == 2


def test_a_task_that_waits_for_a_worker_is_logged(
    client: TestClient,
    config: AppConfig,
    auth: dict[str, str],
    fake: FakeProvider,
    caplog: pytest.LogCaptureFixture,
) -> None:
    running = config.step_media.running
    limit = running.max_parallel_tasks

    def waits() -> list[logging.LogRecord]:
        return [r for r in caplog.records if "at most" in r.getMessage()]

    artifact_id = _create(client, auth, [f"Step {i}" for i in range(limit + 1)])
    release = threading.Event()
    fake.before_answer = lambda: release.wait(5)
    try:
        tasks = [
            _start(client, auth, artifact_id, i, f"Step {i}").json()
            for i in range(limit)
        ]
        assert waits() == []
        tasks.append(_start(client, auth, artifact_id, limit, f"Step {limit}").json())
    finally:
        release.set()
    [record] = waits()
    assert tasks[-1]["task_id"] in record.getMessage()
    assert record.levelname == running.reached_max_parallel_tasks_log_level
    for task in tasks:
        _wait(client, auth, task)


def test_a_step_that_moves_while_drawn_gets_its_image(
    client: TestClient, auth: dict[str, str], config: AppConfig, fake: FakeProvider
) -> None:
    artifact_id = _create(client, auth, STEPS)
    go, drawing = threading.Event(), threading.Event()

    def hold() -> None:
        drawing.set()
        assert go.wait(5)

    fake.before_answer = hold
    moved = _start(client, auth, artifact_id, 0, "Squats").json()
    removed = _start(client, auth, artifact_id, 1, "Plank").json()
    again = _start(client, auth, artifact_id, 0, "Squats", kind="video").json()
    assert again["task_id"] == moved["task_id"]
    assert drawing.wait(5)
    _save(client, auth, artifact_id, ["Rest", "Lunges", "Squats"])
    go.set()
    moved = _wait(client, auth, moved)
    assert moved["saved_step_index"] == 2
    removed = _wait(client, auth, removed)
    assert removed["error"]["code"] == config.step_media.answers.step_changed.code
    steps = _steps(client, auth, artifact_id)
    assert [s.get("media") for s in steps] == [None, None, moved["media"]]


def test_undo_takes_the_image_off(client: TestClient, auth: dict[str, str]) -> None:
    artifact_id = _create(client, auth, STEPS)
    before = _steps(client, auth, artifact_id)
    _draw(client, auth, artifact_id, 0, "Squats")
    undone = client.post(f"/artifacts/{artifact_id}/undo", headers=auth).json()
    assert undone["undone_origin"] == "ai"
    assert undone["artifact"]["document"]["steps"] == before


def test_saving_keeps_moves_and_removes_images(
    client: TestClient, headers: dict[str, str], auth: dict[str, str]
) -> None:
    artifact_id = _create(client, auth, STEPS)
    squats = _draw(client, auth, artifact_id, 0, "Squats")["media"]
    plank = _draw(client, auth, artifact_id, 1, "Plank")["media"]

    # A client that does not know the field sends it for no step.
    saved = _save(client, auth, artifact_id, ["Plank", "Squats", "New"])
    assert saved["repairs"] == []
    steps = saved["artifact"]["document"]["steps"]
    assert [s.get("media") for s in steps] == [plank, squats, None]

    # null takes an image off, and an image can go on any step.
    sent = [{"text": "Plank", "media": None}, {"text": "New", "media": squats}]
    steps = _save(client, auth, artifact_id, sent)["artifact"]["document"]["steps"]
    assert [s.get("media") for s in steps] == [None, squats]

    # Of steps with the same text, one image is not given out twice.
    sent = [{"text": "New"}, {"text": "New", "media": squats}]
    steps = _save(client, auth, artifact_id, sent)["artifact"]["document"]["steps"]
    assert [s.get("media") for s in steps] == [None, squats]

    # Another user's image, or none at all, is not taken.
    ben = _register(client, headers, "Ben")
    for media in (squats, {"id": "m_nope"}, "m_nope"):
        body = {"title": "Stolen", "steps": [{"text": "Squats", "media": media}]}
        saved = client.post("/artifacts", json=body, headers=ben).json()
        assert len(saved["repairs"]) == 1
        assert "media" not in saved["artifact"]["document"]["steps"][0]


def _timed_squats(client: TestClient, auth: dict[str, str]) -> tuple[int, Any]:
    """A timed artifact with an image on its first step."""
    steps = [{"text": "Squats", "seconds": 30}, {"text": "Plank", "seconds": 30}]
    artifact_id = _create(client, auth, steps)
    media = _draw(client, auth, artifact_id, 0, "Squats")["media"]
    return artifact_id, media


def test_a_step_of_another_kind_that_is_dropped_takes_no_image(
    client: TestClient, auth: dict[str, str]
) -> None:
    kept = [{"text": "Squats", "seconds": 30}, {"text": "Plank", "seconds": 30}]
    for dropped in (
        # Names the image.
        {"text": "Jumps", "reps": 5, "media": "the image"},
        # Would be given it, as the first step with the text.
        {"text": "Squats", "reps": 5},
    ):
        artifact_id, media = _timed_squats(client, auth)
        if "media" in dropped:
            dropped["media"] = media
        _save(client, auth, artifact_id, [dropped, *kept])
        saved = _steps(client, auth, artifact_id)
        assert [s["text"] for s in saved] == ["Squats", "Plank"]
        assert saved[0].get("media") == media, dropped


def test_a_step_past_the_limit_takes_no_image(
    client: TestClient, auth: dict[str, str], config: AppConfig
) -> None:
    artifact_id, media = _timed_squats(client, auth)
    limit = config.artifacts.limits.max_steps
    filler = [{"text": "Rest", "seconds": 5}] * (limit - 1)
    past = {"text": "Jumps", "seconds": 5, "media": media}
    steps = [{"text": "Squats", "seconds": 30}, *filler, past]
    _save(client, auth, artifact_id, steps)
    saved = _steps(client, auth, artifact_id)
    assert len(saved) == limit
    assert saved[0].get("media") == media


def test_a_remake_keeps_images_and_is_not_shown_them(
    client: TestClient, auth: dict[str, str], fake: FakeProvider
) -> None:
    artifact_id = _create(client, auth, STEPS)
    early = _draw(client, auth, artifact_id, 0, "Squats")["media"]
    step = {"seconds": None, "reps": None, "answer": None}
    fake.texts["RemakeArtifactOutput"] = json.dumps(
        {
            "title": "Workout",
            "description": "",
            "step_kind": "unmeasured",
            "steps": [{"text": t, **step} for t in ("Plank", "Squats", "Jumps")],
            "playlist": {"shuffle": False, "random": False, "repeat": False},
            "remake_placeholders": [],
            "new_artifact": False,
        }
    )
    go, writing = threading.Event(), threading.Event()

    def hold() -> None:
        writing.set()
        assert go.wait(5)

    fake.before_answer = hold
    body = {"artifact_id": artifact_id, "prompt": "Add jumps"}
    remake = client.post("/artifact-tasks/remake", json=body, headers=auth).json()
    assert writing.wait(5)
    # An image added while the agent writes does not refuse the remake.
    fake.before_answer = None
    late = _draw(client, auth, artifact_id, 1, "Plank")["media"]
    go.set()
    deadline = time.monotonic() + 5
    while remake["status"] == "pending":
        assert time.monotonic() < deadline
        time.sleep(0.01)
        path = f"/artifact-tasks/{remake['task_id']}"
        remake = client.get(path, headers=auth).json()
    assert remake["status"] == "succeeded", remake["error"]
    steps = _steps(client, auth, artifact_id)
    assert [s.get("media") for s in steps] == [late, early, None]
    [request] = fake.requests
    assert early["id"] not in request.user_prompt + request.system_prompt


def test_the_call_log_names_the_image_and_events_are_sent(
    client: TestClient,
    auth: dict[str, str],
    db: Session,
    telemetry_store: TelemetryStore,
) -> None:
    artifact_id = _create(client, auth, [{"text": "2 + 2?", "answer": "4"}])
    task = _draw(client, auth, artifact_id, 0, "2 + 2?")
    [call] = db.scalars(select(AgentCall)).all()
    assert json.loads(call.output or "") == {
        "media_id": task["media"]["id"],
        "kind": "image",
    }
    reference = task["reference"]["reference"]
    assert json.loads(call.model_input)["reference"] == reference
    assert "answer" not in json.loads(call.input)
    events = {e.event: e.event_data or {} for e in telemetry_store.read()}
    requested = events["step_media_requested"]
    assert requested["reference_chosen"] is False
    assert requested["reference_id"] == reference["id"]
    assert requested["step_text"] == "2 + 2?"
    # step_media_finished tells it.
    assert "artifact_updated" not in events
    finished = events["step_media_finished"]
    assert finished["media_id"] == task["media"]["id"]
    assert finished["step_index"] == task["saved_step_index"]
    assert finished["agent_call_id"] == str(call.id)


@pytest.mark.parametrize("kind", ["image", "video"])
def test_nothing_is_saved_for_a_user_deleted_while_drawing(
    client: TestClient,
    auth: dict[str, str],
    config: AppConfig,
    fake: FakeProvider,
    telemetry_store: TelemetryStore,
    db: Session,
    kind: str,
) -> None:
    artifact_id = _create(client, auth, STEPS)

    def delete_user() -> None:
        users.delete(db, config, db.scalars(select(User)).one())

    fake.before_answer = delete_user
    _start(client, auth, artifact_id, 0, "Squats", kind=kind)
    deadline = time.monotonic() + 5
    while not (
        finished := [
            r for r in telemetry_store.read() if r.event == "step_media_finished"
        ]
    ):
        assert time.monotonic() < deadline, "task did not finish"
        time.sleep(0.01)
    db.expire_all()
    assert db.scalars(select(Media.id)).all() == []
    assert finished[0].event_data["error_code"] == (
        config.users.answers.user_not_found.code
    )
    # The call was made and paid for, so it is logged, without the drawing.
    call = db.scalars(select(AgentCall).order_by(AgentCall.id.desc())).first()
    assert call is not None
    assert (call.user_id, call.output, call.tokens_output) == (None, None, 3)


def test_only_old_images_no_document_names_are_deleted(
    client: TestClient, auth: dict[str, str], config: AppConfig, db: Session
) -> None:
    user = db.scalars(select(User)).one()
    artifact_id = _create(client, auth, STEPS)
    replaced = _draw(client, auth, artifact_id, 0, "Squats")["media"]["id"]
    shown = _draw(client, auth, artifact_id, 0, "Squats")["media"]["id"]
    data = image_bytes(MediaKind.IMAGE)
    orphan = add_media(db, data, MediaKind.IMAGE, user.id)
    nobodys = add_media(db, data, MediaKind.IMAGE, None)
    days = config.step_media.unused.keep_days + 1
    db.execute(sa_update(Media).values(created_at=utc_now() - timedelta(days=days)))
    fresh = add_media(db, data, MediaKind.IMAGE, user.id)
    db.commit()
    delete_unused(db, config, user)
    left = set(db.scalars(select(Media.id)))
    # The replaced one can still come back with undo.
    assert left == {replaced, shown, fresh}
    assert not left & {orphan, nobodys}


@pytest.mark.parametrize("first", ["save", "cleanup"])
def test_a_save_and_a_cleanup_at_once_leave_no_missing_image(
    client: TestClient,
    auth: dict[str, str],
    config: AppConfig,
    db: Session,
    monkeypatch: pytest.MonkeyPatch,
    first: str,
) -> None:
    """The one that comes second starts once the first has done its reads."""
    artifact_id = _create(client, auth, STEPS)
    user = db.scalars(select(User)).one()
    old = add_media(db, image_bytes(MediaKind.IMAGE), MediaKind.IMAGE, user.id)
    days = config.step_media.unused.keep_days + 1
    db.execute(sa_update(Media).values(created_at=utc_now() - timedelta(days=days)))
    db.commit()
    others: list[threading.Thread] = []

    def save() -> None:
        steps = [{"text": "Squats", "media": {"id": old}}]
        _save(client, auth, artifact_id, steps)

    def clean_up() -> None:
        with client.app.state.session_factory() as session:  # type: ignore[attr-defined]
            delete_unused(session, config, session.get_one(User, user.id))

    def start_second() -> None:
        if not others:
            others.append(
                threading.Thread(target=clean_up if first == "save" else save)
            )
            others[0].start()
            # Long enough to finish, unless it waits for the first.
            others[0].join(0.5)

    if first == "save":
        read_kinds = store.kinds_of

        def kinds_of(*args: Any) -> Any:
            found = read_kinds(*args)
            start_second()
            return found

        monkeypatch.setattr(artifacts, "kinds_of", kinds_of)
        save()
    else:
        pattern = store._MEDIA_ID

        class Pattern:
            def findall(self, text: str) -> list[str]:
                found: list[str] = pattern.findall(text)
                start_second()
                return found

        monkeypatch.setattr(store, "_MEDIA_ID", Pattern())
        clean_up()
    others[0].join()
    db.expire_all()
    left = set(db.scalars(select(Media.id)))
    named = _steps(client, auth, artifact_id)[0].get("media")
    # The first one wins.
    assert left == ({old} if first == "save" else set())
    assert (named is not None) == (first == "save")


def test_a_save_that_changes_nothing_holds_no_lock(
    client: TestClient, auth: dict[str, str], db: Session
) -> None:
    artifact_id = _create(client, auth, STEPS)
    media = _draw(client, auth, artifact_id, 0, "Squats")["media"]
    with client.app.state.session_factory() as session:  # type: ignore[attr-defined]
        config = client.app.state.config  # type: ignore[attr-defined]
        user = session.scalars(select(User)).one()
        content = ArtifactContent.model_validate(
            {"title": "Workout", "steps": [{"text": "Squats", "media": media}]}
        )
        for _ in range(2):
            artifacts.update(session, config, user, artifact_id, content)
        db.execute(sa_update(User).values(name=User.name))
        db.commit()


def test_an_image_of_the_wrong_kind_is_refused(client: TestClient, db: Session) -> None:
    for data, kind in [
        (image_bytes(MediaKind.VIDEO), MediaKind.IMAGE),
        (image_bytes(MediaKind.IMAGE), MediaKind.VIDEO),
        (image_bytes(MediaKind.IMAGE)[:20], MediaKind.IMAGE),
    ]:
        with pytest.raises(InvalidMediaError):
            add_media(db, data, kind, None)
    assert read_media(db, "m_nope") is None


def test_integration_script(client: TestClient, config: AppConfig) -> None:
    script = load_module(REPO_ROOT / "scripts" / "integration_tests" / "step_media.py")
    script.run(client, config, interval=0.01)


def test_integration_script_takes_a_task_that_ended_at_once() -> None:
    script = load_module(REPO_ROOT / "scripts" / "integration_tests" / "step_media.py")
    ended = {"task_id": "t_1", "status": "succeeded", "client_polling": None}
    # It is not polled, so no client is needed.
    assert script.poll(None, {}, ended, 0) == ended
