"""End-to-end test of the coach voices and text to speech against a running
service.

    uv run serve
    uv run python scripts/integration_tests/speech.py
    uv run python scripts/integration_tests/speech.py --base-url http://host:port

Calls the real provider, so the service needs its key in .env; each run asks
for one new text, so at most one call is billed. Reads the voices, registers
a new user, picks a voice in the settings, then asks for a text twice in that
voice: the second answer comes from the cache. Also checks the errors a client
can get. Prints each step and exits 1 at the first check that fails. The tests
run the same checks against the app in memory, with a faked provider.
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


TIMEOUT = 30


def run(client: httpx2.Client, config: AppConfig) -> None:
    """Every check, through client. Raises CheckFailed at the first failure."""
    headers = headers_for(config)
    answers = config.speech.answers

    response = client.get("/content/voices", headers=headers)
    body = response.json()
    ids = [v["id"] for v in body.get("voices", [])]
    _check(
        response.status_code == 200 and body["default"] in ids,
        "list the coach voices",
        response,
    )

    auth = register(client, headers)
    voice_id = ids[-1]
    response = client.patch(
        "/users/me/settings", json={"voice_id": voice_id}, headers=auth
    )
    _check(
        response.status_code == 200 and response.json()["voice_id"] == voice_id,
        "pick a coach voice",
        response,
    )

    # New each run, so the first call is not answered from the cache.
    text = f"Integration check {uuid.uuid4().hex[:6]}. Breathe in."
    speak = {"text": text, "voice_id": voice_id}
    first = client.post("/speech", json=speak, headers=auth)
    content_type = config.speech.provider.audio_content_type
    _check(
        first.status_code == 200
        and first.headers["content-type"] == content_type
        and len(first.content) > 0,
        "speak a text",
        first,
    )
    second = client.post("/speech", json=speak, headers=auth)
    _check(
        second.status_code == 200 and second.content == first.content,
        "the same text again gives the same audio",
        second,
    )

    response = client.post("/speech", json=speak, headers=headers)
    _check(response.status_code == 401, "speech needs login", response)

    too_long = "x" * (config.speech.text.max_length + 1)
    bad: list[tuple[dict[str, Any], str]] = [
        ({**speak, "text": "  "}, answers.text_invalid.code),
        ({**speak, "text": too_long}, answers.text_invalid.code),
        ({**speak, "voice_id": "nobody"}, answers.voice_unknown.code),
    ]
    for request, code in bad:
        response = client.post("/speech", json=request, headers=auth)
        _check(
            response.status_code == 422 and response.json()["error"]["code"] == code,
            f"a bad speech request is refused with {code}",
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
