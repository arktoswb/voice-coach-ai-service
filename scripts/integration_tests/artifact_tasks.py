"""End-to-end test of creating and remaking artifacts with AI, against a
running service.

    uv run serve
    uv run python scripts/integration_tests/artifact_tasks.py
    uv run python scripts/integration_tests/artifact_tasks.py --base-url http://host:port

Calls the real provider, so the service needs its key in .env, and each run
makes two agent calls. Registers a new user, creates an artifact by hand for
the agents to read, then starts a create task and a remake task and polls each
as a client would, as each task's client_polling says, and undoes the
remake, whether it replaced the artifact or saved a new one. Also checks
the errors a client can get. Prints each step and exits 1 at the first check
that fails. The tests run the same checks against the app in memory, with a
faked provider.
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
    interval: float | None = None,
) -> dict[str, Any]:
    """The task once it is no longer pending, polled as its client_polling
    says, or every interval when given. Raises CheckFailed when it is still
    pending after give_up_after_seconds."""
    started = time.monotonic()
    # A fast task may have ended before the answer that started it was made.
    while task["status"] == "pending":
        polling = task["client_polling"]
        if polling is None:
            raise CheckFailed("a pending task does not say how to poll it")
        if time.monotonic() > started + polling["give_up_after_seconds"]:
            raise CheckFailed(f"task {task['task_id']} still pending")
        time.sleep(polling["interval_seconds"] if interval is None else interval)
        response = client.get(f"/artifact-tasks/{task['task_id']}", headers=auth)
        _check(response.status_code == 200, "poll the task", response)
        task = response.json()
    _check(task["client_polling"] is None, "an ended task has no client_polling")
    return task


def run(
    client: httpx2.Client, config: AppConfig, interval: float | None = None
) -> None:
    """Every check, through client. Raises CheckFailed at the first failure.
    interval overrides the poll interval the service sends."""
    headers = headers_for(config)
    limits = config.artifacts.limits
    answers = config.artifact_tasks.answers

    name = f"it-{uuid.uuid4().hex[:12]}"
    response = client.post("/users", json={"name": name}, headers=headers)
    _check(response.status_code == 201, "register a new user", response)
    auth = {**headers, "Authorization": f"Bearer {response.json()['token']}"}

    yoga = {"title": "Morning yoga", "steps": ["Mountain pose. 1 minute"]}
    response = client.post("/artifacts", json=yoga, headers=auth)
    _check(response.status_code == 201, "create an artifact for context", response)

    prompt = "A 10 minute bodyweight workout: squats, push-ups and a plank."
    response = client.post(
        "/artifact-tasks/create", json={"prompt": prompt}, headers=auth
    )
    _check(
        response.status_code == 202
        and response.json()["kind"] == "create"
        and response.json()["prompt"] == prompt,
        "start a create task",
        response,
    )
    task = poll(client, auth, response.json(), interval)
    _check(
        task["status"] == "succeeded" and task["error"] is None,
        "the create task succeeds",
    )
    document = task["artifact"]["document"]
    artifact_id = task["saved_artifact_id"]
    _check(
        task["saved_as"] == "new"
        and task["artifact"]["id"] == artifact_id
        and len(document["steps"]) >= 1
        and 1 <= len(document["remake_placeholders"]) <= limits.max_remake_placeholders
        and document["ai_can_read"] is config.artifacts.ai_can_read_default
        and task["artifact"]["can_undo"] is False,
        "the created artifact plays and has remake placeholders",
    )

    response = client.put(
        f"/artifacts/{artifact_id}/ai-access", json={"ai_can_read": False}, headers=auth
    )
    _check(response.status_code == 200, "turn the AI permission off", response)

    remake = {"artifact_id": artifact_id, "prompt": document["remake_placeholders"][0]}
    response = client.post("/artifact-tasks/remake", json=remake, headers=auth)
    _check(
        response.status_code == 202 and response.json()["kind"] == "remake",
        "start a remake task with a placeholder suggestion",
        response,
    )
    task = poll(client, auth, response.json(), interval)
    saved = task["artifact"]
    _check(
        task["status"] == "succeeded"
        and task["artifact_id"] == artifact_id
        and saved["id"] == task["saved_artifact_id"]
        and len(saved["document"]["steps"]) >= 1
        and saved["can_undo"] is True,
        f"the remake task succeeds, saved as {task['saved_as']}",
    )
    replaced = task["saved_as"] == "replaced"
    if replaced:
        _check(
            saved["id"] == artifact_id and saved["document"]["ai_can_read"] is False,
            "the remake replaced the artifact and kept the AI permission",
        )
    response = client.get("/artifacts", headers=auth)
    count = 2 if replaced else 3
    _check(
        len(response.json()["artifacts"]) == count,
        "a remake that replaces adds no artifact; one saved as new adds one",
        response,
    )

    response = client.post(f"/artifacts/{saved['id']}/undo", headers=auth)
    undone = response.json()
    _check(
        response.status_code == 200 and undone["undone_origin"] == "ai",
        "undo the remake",
        response,
    )
    if replaced:
        _check(
            undone["artifact"]["document"] == {**document, "ai_can_read": False}
            and undone["artifact"]["can_undo"] is False,
            "undo puts the content back and keeps the AI permission",
        )
    else:
        response = client.get(f"/artifacts/{saved['id']}", headers=auth)
        _check(response.status_code == 404, "undo deletes the new artifact", response)
    response = client.post(f"/artifacts/{artifact_id}/undo", headers=auth)
    _check(
        response.status_code == 404
        and response.json()["error"]["code"]
        == config.artifacts.answers.nothing_to_undo.code,
        "nothing more to undo",
        response,
    )

    response = client.post("/artifact-tasks/create", json={"prompt": " "}, headers=auth)
    _check(
        response.status_code == 422
        and response.json()["error"]["code"] == answers.prompt_invalid.code,
        "an empty request is refused",
        response,
    )
    missing = {"artifact_id": 10**9, "prompt": "Longer"}
    response = client.post("/artifact-tasks/remake", json=missing, headers=auth)
    _check(
        response.status_code == 404
        and response.json()["error"]["code"] == config.artifacts.answers.not_found.code,
        "remaking a missing artifact is refused",
        response,
    )
    response = client.get("/artifact-tasks/t_nope", headers=auth)
    _check(
        response.status_code == 404
        and response.json()["error"]["code"] == answers.task_not_found.code,
        "an unknown task is not found",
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
