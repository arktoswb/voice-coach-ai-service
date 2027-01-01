"""End-to-end test of drawing images and videos of steps with AI, against a
running service.

    uv run serve
    uv run python scripts/integration_tests/step_media.py
    uv run python scripts/integration_tests/step_media.py --base-url http://host:port

Calls the real providers, so the service needs OPENAI_API_KEY and
GEMINI_API_KEY in .env, and each run draws one image and one video, at the same
time. Registers a new user with one artifact, lists the references of a step,
starts both tasks and polls them as a client would, loads what they drew as a
browser would, and undoes one. Also checks the errors a client can get. Prints
each step and exits 1 at the first check that fails. The tests run the same
checks against the app in memory, with a faked provider.
"""

import argparse
import json
import sys
import time
import uuid
from collections.abc import Sequence
from typing import Any

import httpx2

from app.core.config import AppConfig, load_config


class CheckFailed(Exception):
    pass


def _check(condition: bool, what: str, response: httpx2.Response | None = None) -> None:
    if not condition:
        body = f": {response.status_code} {response.text}" if response else ""
        raise CheckFailed(f"{what}{body}")
    print(f"ok  {what}")


def headers_for(config: AppConfig) -> dict[str, str]:
    """The headers every client call sends."""
    check = config.api.version_check
    telemetry = config.telemetry.contract.request_headers
    return {
        check.requested_api_version_header: config.versions.current.version,
        check.client_version_header: "integration-test",
        telemetry.session_id: f"it_{uuid.uuid4().hex[:8]}",
        telemetry.client_system: json.dumps({"client": "website"}),
    }


def poll(
    client: httpx2.Client,
    auth: dict[str, str],
    task: dict[str, Any],
    interval: float | None,
) -> dict[str, Any]:
    """The task once it is no longer pending, polled as its client_polling
    says, or every interval when given."""
    started = time.monotonic()
    # A fast task may have ended before the answer that started it was made.
    while task["status"] == "pending":
        polling = task["client_polling"]
        if polling is None:
            raise CheckFailed("a pending task does not say how to poll it")
        if time.monotonic() > started + polling["give_up_after_seconds"]:
            raise CheckFailed(f"task {task['task_id']} still pending")
        time.sleep(polling["interval_seconds"] if interval is None else interval)
        response = client.get(f"/step-media-tasks/{task['task_id']}", headers=auth)
        if response.status_code != 200:
            raise CheckFailed(f"poll: {response.status_code} {response.text}")
        task = response.json()
    _check(task["client_polling"] is None, "an ended task has no client_polling")
    return task


def run(
    client: httpx2.Client, config: AppConfig, interval: float | None = None
) -> None:
    """Every check, through client. Raises CheckFailed at the first failure.
    interval overrides the poll interval the service sends."""
    headers = headers_for(config)
    answers = config.step_media.answers

    name = f"it-{uuid.uuid4().hex[:12]}"
    response = client.post("/users", json={"name": name}, headers=headers)
    _check(response.status_code == 201, "register a new user", response)
    auth = {**headers, "Authorization": f"Bearer {response.json()['token']}"}

    texts = ["Jumping jacks", "Plank"]
    body: dict[str, Any] = {"title": "Morning workout", "steps": texts}
    response = client.post("/artifacts", json=body, headers=auth)
    _check(response.status_code == 201, "create an artifact", response)
    artifact_id = response.json()["artifact"]["id"]

    path = f"/artifacts/{artifact_id}/steps/0/references"
    response = client.get(path, headers=auth)
    _check(response.status_code == 200, "list the references of a step", response)
    references = response.json()["references"]
    theme = config.users.settings.default_theme
    _check(
        references[0]["source"] == "default" and references[0]["theme"] == theme,
        "a user with no images is offered the theme's default ones first",
    )
    response = client.get(references[0]["still_url"])
    _check(response.status_code == 200, "a default image loads", response)

    tasks = []
    for index, kind in enumerate(("video", "image")):
        body = {
            "artifact_id": artifact_id,
            "step_index": index,
            "step_text": texts[index],
            "kind": kind,
        }
        response = client.post("/step-media-tasks", json=body, headers=auth)
        _check(response.status_code == 202, f"start drawing: {kind}", response)
        tasks.append(response.json())
    for task in tasks:
        task = poll(client, auth, task, interval)
        kind, error = task["kind"], task["error"]
        _check(task["status"] == "succeeded", f"the {kind} is drawn, error {error}")
        response = client.get(f"/media/{task['media']['id']}")
        expected = "video/mp4" if kind == "video" else "image/webp"
        _check(
            response.status_code == 200
            and response.headers["content-type"] == expected,
            f"the {kind} loads without login, {len(response.content) // 1024} KB",
        )
        part = client.get(
            f"/media/{task['media']['id']}", headers={"Range": "bytes=0-1"}
        )
        _check(
            part.status_code == 206 and part.content == response.content[:2],
            f"a part of the {kind} loads, as browsers ask for videos",
        )
        response = client.get(f"/media/{task['media']['id']}/still")
        _check(response.status_code == 200, f"the {kind} has a still", response)

    response = client.get(f"/artifacts/{artifact_id}", headers=auth)
    steps = response.json()["document"]["steps"]
    _check([s["media"]["kind"] for s in steps] == ["video", "image"], "both are saved")
    references = client.get(path, headers=auth).json()["references"]
    _check(
        [r["reference"]["id"] for r in references[:2]]
        == [s["media"]["id"] for s in steps],
        "the artifact's own images are offered first, the closest before others",
    )
    response = client.post(f"/artifacts/{artifact_id}/undo", headers=auth)
    steps = response.json()["artifact"]["document"]["steps"]
    _check(sum("media" in s for s in steps) == 1, "undo takes one off", response)

    body = {**body, "step_text": "Something else"}
    response = client.post("/step-media-tasks", json=body, headers=auth)
    _check(
        response.json()["error"]["code"] == answers.step_not_found.code,
        "a step that is not there is refused",
        response,
    )


def main(argv: Sequence[str] | None = None) -> int:
    config = load_config()
    server = config.server
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--base-url", default=f"http://{server.host}:{server.port}")
    args = parser.parse_args(argv)
    try:
        with httpx2.Client(base_url=args.base_url, timeout=30) as client:
            run(client, config)
    except CheckFailed as failure:
        print(f"FAILED  {failure}")
        return 1
    except httpx2.HTTPError as error:
        print(f"FAILED  cannot reach {args.base_url}: {error}")
        return 1
    print("All checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
