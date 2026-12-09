"""End-to-end test of feature requests and contact messages against a running
service.

    uv run serve
    uv run python scripts/integration_tests/feedback.py
    uv run python scripts/integration_tests/feedback.py --base-url http://host:port

Sends a contact message before login, registers a new user, then sends a
feature request and a contact message as that user. Also checks the errors a
client can get. Prints each step and exits 1 at the first check that fails.
The tests run the same checks against the app in memory.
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
    answers = config.feedback.answers

    message = {"name": "Ann", "email": "ann@example.com", "message": "Hello there"}
    response = client.post("/contact-messages", json=message, headers=headers)
    _check(
        response.status_code == 201 and "id" in response.json(),
        "send a contact message before login",
        response,
    )

    response = client.post("/feature-requests", json={"message": "x"}, headers=headers)
    _check(response.status_code == 401, "a feature request needs login", response)

    auth = register(client, headers)
    response = client.post(
        "/feature-requests", json={"message": "A dark mode timer"}, headers=auth
    )
    _check(response.status_code == 201, "send a feature request", response)

    response = client.post(
        "/contact-messages", json={"message": "Thanks!"}, headers=auth
    )
    _check(response.status_code == 201, "send a contact message logged in", response)

    for path in ["/feature-requests", "/contact-messages"]:
        response = client.post(path, json={"message": "   "}, headers=auth)
        _check(
            response.status_code == 422
            and response.json()["error"]["code"] == answers.message_invalid.code,
            f"an empty message is refused by {path}",
            response,
        )

    too_long = "x" * (config.feedback.contact_message.email_max_length + 1)
    response = client.post(
        "/contact-messages", json={"email": too_long, "message": "Hi"}, headers=auth
    )
    _check(
        response.status_code == 422
        and response.json()["error"]["code"] == answers.field_too_long.code
        and response.json()["error"]["field"] == "email",
        "a too long email is refused",
        response,
    )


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
