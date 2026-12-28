"""End-to-end test of the Session Log against a running service.

    uv run serve
    uv run python scripts/integration_tests/session_log.py
    uv run python scripts/integration_tests/session_log.py --base-url http://host:port

Registers a new user, adds entries to the Session Log, lists, edits and deletes
them. Also checks the errors a client can get. Prints each step and exits 1 at
the first check that fails. The tests run the same checks against the app in
memory.
"""

import argparse
import json
import sys
import uuid
from collections.abc import Sequence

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
    _check(response.json() == {"entries": []}, "a new user has no entries", response)

    text = "Morning yoga, 10 minutes.\nDownward dog felt easier."
    response = client.post("/session-log", json={"text": f" {text}\n"}, headers=auth)
    entry = response.json()
    _check(
        response.status_code == 201
        and entry["text"] == text
        and entry["updated_at"] == entry["created_at"],
        "add an entry",
        response,
    )
    path = f"/session-log/{entry['id']}"
    response = client.post("/session-log", json={"text": "A walk"}, headers=auth)
    _check(response.status_code == 201, "add another entry", response)
    second = response.json()

    response = client.put(path, json={"text": "Morning yoga"}, headers=auth)
    edited = response.json()
    _check(
        response.status_code == 200
        and edited["text"] == "Morning yoga"
        and edited["created_at"] == entry["created_at"]
        and edited["updated_at"] > entry["updated_at"],
        "edit the first entry",
        response,
    )
    response = client.get("/session-log", headers=auth)
    _check(
        response.json() == {"entries": [second, edited]},
        "entries are listed newest first, with the edit",
        response,
    )

    rules = config.session_log
    for what, bad in [
        ("an empty", " "),
        ("a too long", "x" * (rules.text_max_length + 1)),
    ]:
        for method, url in [("POST", "/session-log"), ("PUT", path)]:
            response = client.request(method, url, json={"text": bad}, headers=auth)
            _check(
                response.status_code == 422
                and response.json()["error"]["code"] == rules.answers.text_invalid.code,
                f"{method} refuses {what} text",
                response,
            )

    other = register(client, headers)
    response = client.put(path, json={"text": "Mine"}, headers=other)
    _check(response.status_code == 404, "another user cannot edit it", response)
    response = client.delete(path, headers=other)
    _check(response.status_code == 404, "another user cannot delete it", response)

    response = client.delete(path, headers=auth)
    _check(response.status_code == 204, "delete an entry", response)
    for method in ["PUT", "DELETE"]:
        body = {"text": "Back"} if method == "PUT" else None
        response = client.request(method, path, json=body, headers=auth)
        _check(
            response.status_code == 404
            and response.json()["error"]["code"] == rules.answers.not_found.code,
            f"{method} of a deleted entry is refused",
            response,
        )
    response = client.get("/session-log", headers=auth)
    _check(response.json() == {"entries": [second]}, "the other entry stays", response)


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
