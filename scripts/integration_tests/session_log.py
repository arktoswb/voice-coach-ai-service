"""End-to-end test of the Session Log against a running service.

    uv run serve
    uv run python scripts/integration_tests/session_log.py
    uv run python scripts/integration_tests/session_log.py --base-url http://host:port

Registers a new user, creates an artifact, then logs two sessions of it as the
player would, with the steps done, lists them, checks a row keeps the
artifact's title and steps after the artifact is changed and deleted, and
deletes a row. Also checks the errors a client can
get. Prints each step and exits 1 at the first check that fails. The tests run
the same checks against the app in memory.
"""

import argparse
import json
import sys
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


def register(client: httpx2.Client, headers: dict[str, str]) -> dict[str, str]:
    """The headers of a new user, logged in."""
    name = f"it-{uuid.uuid4().hex[:12]}"
    response = client.post("/users", json={"name": name}, headers=headers)
    _check(response.status_code == 201, "register a new user", response)
    return {**headers, "Authorization": f"Bearer {response.json()['token']}"}


TIMEOUT = 10


def run(client: httpx2.Client, config: AppConfig) -> None:
    """Every check, through client. Raises CheckFailed at the first failure."""
    headers = headers_for(config)
    auth = register(client, headers)

    response = client.get("/session-log", headers=auth)
    _check(response.json() == {"sessions": []}, "a new user has no sessions", response)

    content = {
        "title": "Morning yoga",
        "steps": ["Mountain pose. 1 minute", "Downward dog. 45 seconds"],
    }
    response = client.post("/artifacts", json=content, headers=auth)
    _check(response.status_code == 201, "create an artifact", response)
    artifact_id = response.json()["artifact"]["id"]

    first: dict[str, Any] = {
        "artifact_id": artifact_id,
        "started_at": "2026-12-09T07:00:00+01:00",
        "duration_seconds": 600,
        # The second step, then both again: the playlist repeated.
        "steps": [1, 0, 1],
    }
    response = client.post("/session-log", json=first, headers=auth)
    row = response.json()
    _check(
        response.status_code == 201
        and row["artifact_title"] == "Morning yoga"
        and row["duration_seconds"] == 600
        and row["steps"]
        == [
            {"text": "Downward dog", "seconds": 45},
            {"text": "Mountain pose", "seconds": 60},
            {"text": "Downward dog", "seconds": 45},
        ],
        "log a finished session",
        response,
    )
    second = {**first, "started_at": "2026-12-09T08:00:00Z", "steps": []}
    response = client.post("/session-log", json=second, headers=auth)
    _check(response.status_code == 201, "log another session", response)
    second_id = response.json()["id"]

    response = client.get("/session-log", headers=auth)
    ids = [s["id"] for s in response.json()["sessions"]]
    _check(ids == [second_id, row["id"]], "sessions are listed newest first", response)

    limits = config.session_log.limits
    for bad in [
        {**first, "duration_seconds": -1},
        {**first, "steps": [0] * (limits.max_steps_done + 1)},
        {**first, "steps": [2]},
        {**first, "steps": [-1]},
        {**first, "started_at": "2026-12-09T07:00:00"},
    ]:
        response = client.post("/session-log", json=bad, headers=auth)
        _check(
            response.status_code == 422
            and response.json()["error"]["code"]
            == config.session_log.answers.invalid.code,
            f"a bad session is refused: {bad}",
            response,
        )

    response = client.post(
        "/session-log", json={**first, "artifact_id": 0}, headers=auth
    )
    _check(
        response.status_code == 404
        and response.json()["error"]["code"] == config.artifacts.answers.not_found.code,
        "a session of an unknown artifact is refused",
        response,
    )

    changed = {"title": "Evening yoga", "steps": ["Child pose. 1 minute"]}
    response = client.put(f"/artifacts/{artifact_id}", json=changed, headers=auth)
    _check(response.status_code == 200, "change the artifact", response)
    response = client.delete(f"/artifacts/{artifact_id}", headers=auth)
    _check(response.status_code == 204, "delete the artifact", response)
    response = client.get("/session-log", headers=auth)
    kept = [s for s in response.json()["sessions"] if s["id"] == row["id"]]
    _check(
        kept == [row], "rows keep the title and steps they were logged with", response
    )

    response = client.delete(f"/session-log/{second_id}", headers=auth)
    _check(response.status_code == 204, "delete a session", response)
    response = client.delete(f"/session-log/{second_id}", headers=auth)
    _check(
        response.status_code == 404
        and response.json()["error"]["code"]
        == config.session_log.answers.not_found.code,
        "a deleted session is gone",
        response,
    )

    other = register(client, headers)
    response = client.delete(f"/session-log/{row['id']}", headers=other)
    _check(response.status_code == 404, "another user cannot delete it", response)


def main(argv: Sequence[str] | None = None) -> int:
    config = load_config()
    server = config.server
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--base-url", default=f"http://{server.host}:{server.port}")
    args = parser.parse_args(argv)
    try:
        with httpx2.Client(base_url=args.base_url, timeout=TIMEOUT) as client:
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
