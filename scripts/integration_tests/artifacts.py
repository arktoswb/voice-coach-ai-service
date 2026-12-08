"""End-to-end test of coach artifacts against a running service.

    uv run serve
    uv run python scripts/integration_tests/artifacts.py
    uv run python scripts/integration_tests/artifacts.py --base-url http://host:port

Registers a new user, then goes through every artifact endpoint as a client
would: the empty list, create with steps that need repair, get, update, the AI
permission, delete. Also reads the example prompts. Prints each step and exits
1 at the first check that fails. The tests run the same checks against the app
in memory.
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


def run(client: httpx2.Client, config: AppConfig) -> None:
    """Every check, through client. Raises CheckFailed at the first failure."""
    headers = headers_for(config)

    response = client.get("/content/example-prompts", headers=headers)
    ids = [p["id"] for p in response.json().get("prompts", [])]
    _check(response.status_code == 200 and len(ids) > 0, "example prompts", response)

    name = f"it-{uuid.uuid4().hex[:12]}"
    response = client.post("/users", json={"name": name}, headers=headers)
    _check(response.status_code == 201, "register a new user", response)
    auth = {**headers, "Authorization": f"Bearer {response.json()['token']}"}

    response = client.get("/artifacts", headers=auth)
    _check(
        response.json() == {"artifacts": []}, "a new user has no artifacts", response
    )

    content: dict[str, Any] = {
        "title": "  Morning   yoga ",
        "description": "A short flow",
        "steps": ["1. Mountain pose. 1 minute", {"text": "Downward dog"}, "45 seconds"],
        "playlist": {"shuffle": True, "random": True, "repeat": False},
        "voice_commands": [{"phrases": ["switch sides", "pause"], "reply": "Switch."}],
        "remake_placeholders": ["Make it longer"],
    }
    response = client.post("/artifacts", json=content, headers=auth)
    _check(response.status_code == 201, "create an artifact by hand", response)
    created = response.json()
    document = created["artifact"]["document"]
    artifact_id = created["artifact"]["id"]
    _check(
        document["title"] == "Morning yoga"
        and document["step_kind"] == "timed"
        and document["steps"]
        == [
            {"text": "Mountain pose", "seconds": 60},
            {
                "text": "Downward dog",
                "seconds": config.artifacts.repair.default_seconds,
            },
        ]
        and document["playlist"] == {"shuffle": False, "random": True, "repeat": False}
        and document["voice_commands"]
        == [{"phrases": ["switch sides"], "reply": "Switch."}]
        and document["ai_can_read"] is config.artifacts.ai_can_read_default
        and document["schema_version"] == config.artifacts.schema_version,
        "the created artifact is repaired",
        response,
    )
    _check(len(created["repairs"]) == 3, "the repairs are listed", response)

    response = client.get(f"/artifacts/{artifact_id}", headers=auth)
    _check(
        response.status_code == 200 and response.json()["document"] == document,
        "get the artifact",
        response,
    )

    changed = {**content, "step_kind": "counted", "steps": ["Squats. 20 reps"]}
    response = client.put(f"/artifacts/{artifact_id}", json=changed, headers=auth)
    _check(
        response.status_code == 200
        and response.json()["artifact"]["document"]["steps"]
        == [{"text": "Squats", "reps": 20}],
        "update the artifact",
        response,
    )

    response = client.put(
        f"/artifacts/{artifact_id}/ai-access", json={"ai_can_read": False}, headers=auth
    )
    _check(
        response.status_code == 200
        and response.json()["document"]["ai_can_read"] is False,
        "turn the AI permission off",
        response,
    )

    response = client.put(f"/artifacts/{artifact_id}", json=changed, headers=auth)
    _check(
        response.json()["artifact"]["document"]["ai_can_read"] is False,
        "an update keeps the AI permission",
        response,
    )

    bad = {**content, "steps": ["", "30 reps"]}
    response = client.post("/artifacts", json=bad, headers=auth)
    _check(
        response.status_code == 422
        and response.json()["error"]["code"] == config.artifacts.answers.no_steps.code,
        "an artifact with no usable steps is refused",
        response,
    )

    response = client.delete(f"/artifacts/{artifact_id}", headers=auth)
    _check(response.status_code == 204, "delete the artifact", response)
    response = client.get(f"/artifacts/{artifact_id}", headers=auth)
    _check(response.status_code == 404, "a deleted artifact is gone", response)


def main(argv: Sequence[str] | None = None) -> int:
    config = load_config()
    server = config.server
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--base-url", default=f"http://{server.host}:{server.port}")
    args = parser.parse_args(argv)
    try:
        with httpx2.Client(base_url=args.base_url, timeout=10) as client:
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
