"""End-to-end test of the change feed against a running service.

    uv run serve
    uv run python scripts/integration_tests/analytics_change_feed.py
    uv run python scripts/integration_tests/analytics_change_feed.py --base-url http://host:port

Needs ANALYTICS_API_KEY in .env, the same as the service's. Notes where the
feed is now with the snapshot, then writes as a user would: registers, creates
and changes an artifact, logs a session and sends feedback. Reads the changes
in small pages and checks each write is there with the fields analytics gets
from the change feed config, deletes the
artifact and the session and checks their tombstones, checks the snapshot,
then acknowledges and checks what pruning did. Also checks the errors a reader
can get. Prints each step and exits 1 at the first check that fails. The tests
run the same checks against the app in memory.

It acknowledges changes, which deletes them: an analytics service reading the
same feed will be told it fell behind, and rebuild from the snapshot.
"""

import argparse
import json
import sys
import uuid
from collections.abc import Sequence
from typing import Any

import httpx2

from app.core.config import AppConfig, ConfigError, load_config


class CheckFailed(Exception):
    pass


def _check(condition: bool, what: str, response: httpx2.Response | None = None) -> None:
    if not condition:
        body = f": {response.status_code} {response.text}" if response else ""
        raise CheckFailed(f"{what}{body}")
    print(f"ok  {what}")


def _code(response: httpx2.Response) -> str | None:
    try:
        code: str = response.json()["error"]["code"]
    except (ValueError, KeyError, TypeError):
        return None
    return code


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


def analytics_headers(config: AppConfig) -> dict[str, str]:
    """The headers analytics sends: the version headers and the key."""
    check = config.api.version_check
    feed = config.analytics_change_feed
    return {
        check.requested_api_version_header: config.versions.current.version,
        check.client_version_header: "integration-test",
        feed.key_header: config.secrets.require(feed.key_secret),
    }


TIMEOUT = 10
# Small, so reading the changes takes several pages.
PAGE = 3


def read_all(
    client: httpx2.Client, headers: dict[str, str], after: int
) -> tuple[list[dict[str, Any]], int]:
    """Every change after after, page by page, and the last sequence read."""
    changes: list[dict[str, Any]] = []
    while True:
        response = client.get(
            "/analytics/changes",
            params={"after": after, "limit": PAGE},
            headers=headers,
        )
        _check(response.status_code == 200, f"read changes after {after}", response)
        page = response.json()
        _check(len(page["changes"]) <= PAGE, "a page holds at most limit changes")
        changes += page["changes"]
        after = page["next_after"]
        if not page["has_more"]:
            return changes, after


def _latest(
    changes: list[dict[str, Any]], entity: str, entity_id: int
) -> dict[str, Any] | None:
    key = (entity, str(entity_id))
    found = [c for c in changes if (c["entity"], c["entity_id"]) == key]
    return found[-1] if found else None


def run(client: httpx2.Client, config: AppConfig) -> None:
    """Every check, through client. Raises CheckFailed at the first failure."""
    answers = config.analytics_change_feed.answers
    feed_headers = analytics_headers(config)
    no_key = {
        k: v
        for k, v in feed_headers.items()
        if k != config.analytics_change_feed.key_header
    }

    response = client.get("/analytics/snapshot", headers=no_key)
    _check(
        response.status_code == answers.key_invalid.status
        and _code(response) == answers.key_invalid.code,
        "a call without the analytics key is refused",
        response,
    )
    wrong = {**feed_headers, config.analytics_change_feed.key_header: "wrong"}
    response = client.get("/analytics/snapshot", headers=wrong)
    _check(_code(response) == answers.key_invalid.code, "a wrong key is refused")

    response = client.get("/analytics/snapshot", headers=feed_headers)
    _check(response.status_code == 200, "start a snapshot", response)
    start = response.json()
    snapshot_through = start["snapshot_through"]
    _check(
        start["deleted_through"] <= snapshot_through,
        "the snapshot's deleted_through is at most snapshot_through",
    )
    for entity in ["users", "artifacts", "session_logs"]:
        _check(entity in start["entities"], f"the snapshot lists {entity}")
    telemetry = config.analytics_change_feed.telemetry.entity
    _check(
        telemetry not in start["entities"],
        "telemetry events have no snapshot: they are only in the feed",
    )

    # Write as a user would.
    headers = headers_for(config)
    name = f"it-{uuid.uuid4().hex[:12]}"
    response = client.post("/users", json={"name": name}, headers=headers)
    _check(response.status_code == 201, "register a new user", response)
    user_id = response.json()["user"]["id"]
    auth = {**headers, "Authorization": f"Bearer {response.json()['token']}"}

    content = {"title": "Morning yoga", "steps": ["Mountain pose. 1 minute"]}
    response = client.post("/artifacts", json=content, headers=auth)
    _check(response.status_code == 201, "create an artifact", response)
    artifact_id = response.json()["artifact"]["id"]
    changed = {**content, "title": "Evening yoga"}
    response = client.put(f"/artifacts/{artifact_id}", json=changed, headers=auth)
    _check(response.status_code == 200, "change the artifact", response)

    entry = {"text": "Evening yoga, 1 minute"}
    response = client.post("/session-log", json=entry, headers=auth)
    _check(response.status_code == 201, "log a session", response)
    session_id = response.json()["id"]
    response = client.post(
        "/feature-requests", json={"message": "More voices"}, headers=auth
    )
    _check(response.status_code == 201, "send a feature request", response)
    request_id = response.json()["id"]
    response = client.post(
        "/contact-messages", json={"message": "Hello"}, headers=headers
    )
    _check(response.status_code == 201, "send a contact message", response)
    message_id = response.json()["id"]

    changes, last = read_all(client, feed_headers, snapshot_through)
    sequences = [c["sequence"] for c in changes]
    _check(
        sequences == sorted(sequences) and all(s > snapshot_through for s in sequences),
        "changes come after snapshot_through, in order",
    )
    user = _latest(changes, "users", user_id)
    _check(
        user is not None
        and user["operation"] == "upsert"
        and user["payload"]["name"] == name,
        "the new user is in the feed with its row",
    )
    entities = config.analytics_change_feed.entities
    artifact = _latest(changes, "artifacts", artifact_id)
    _check(
        artifact is not None
        and artifact["payload"]["document"]["title"] == "Evening yoga"
        and list(artifact["payload"]) == entities["artifacts"].fields,
        "the changed artifact is in the feed with the fields analytics gets",
    )
    artifact_writes = [c for c in changes if c["entity"] == "artifacts"]
    _check(
        len([c for c in artifact_writes if c["entity_id"] == str(artifact_id)]) == 2,
        "creating and changing the artifact are two changes",
    )
    for entity, entity_id in [
        ("session_logs", session_id),
        ("feature_requests", request_id),
        ("contact_messages", message_id),
    ]:
        found = _latest(changes, entity, entity_id)
        fields = config.analytics_change_feed.entities[entity].fields
        _check(
            found is not None and list(found["payload"]) == fields,
            f"the new {entity} is in the feed with the fields analytics gets",
        )
    events = [
        c["payload"]["event"]
        for c in changes
        if c["entity"] == telemetry and c["payload"]["user_id"] == str(user_id)
    ]
    _check(
        "user_registered" in events and "artifact_created" in events,
        "server telemetry events are in the feed",
    )

    for entity, entity_id in [("artifacts", artifact_id), ("session_logs", session_id)]:
        response = client.get(
            f"/analytics/snapshot/{entity}",
            params={"user_id": user_id},
            headers=feed_headers,
        )
        _check(
            response.status_code == 200
            and [r["entity_id"] for r in response.json()["rows"]] == [str(entity_id)],
            f"the {entity} snapshot of one user has only that user's rows",
            response,
        )
    response = client.get(
        "/analytics/snapshot/users", params={"user_id": user_id}, headers=feed_headers
    )
    _check(
        response.status_code == answers.entity_has_no_user.status
        and _code(response) == answers.entity_has_no_user.code,
        "user_id is refused for an entity that has no user",
        response,
    )

    response = client.delete(f"/artifacts/{artifact_id}", headers=auth)
    _check(response.status_code == 204, "delete the artifact", response)
    response = client.delete(f"/session-log/{session_id}", headers=auth)
    _check(response.status_code == 204, "delete the session", response)
    more, last = read_all(client, feed_headers, last)
    for entity, entity_id in [("artifacts", artifact_id), ("session_logs", session_id)]:
        tombstone = _latest(more, entity, entity_id)
        _check(
            tombstone is not None
            and tombstone["operation"] == "delete"
            and tombstone["payload"] is None
            and tombstone["time"],
            f"deleting from {entity} writes a dated tombstone with no payload",
        )

    response = client.get(
        "/analytics/snapshot/artifacts", params={"limit": PAGE}, headers=feed_headers
    )
    _check(response.status_code == 200, "read a snapshot page", response)
    after_id = 0
    artifact_ids: list[str] = []
    while True:
        response = client.get(
            "/analytics/snapshot/artifacts",
            params={"after_id": after_id, "limit": PAGE},
            headers=feed_headers,
        )
        page = response.json()
        artifact_ids += [row["entity_id"] for row in page["rows"]]
        after_id = page["next_after_id"]
        if not page["has_more"]:
            break
    _check(
        str(artifact_id) not in artifact_ids,
        "the snapshot is the current state: no deleted artifact",
    )
    response = client.get(
        "/analytics/snapshot/users",
        params={"after_id": user_id - 1, "limit": 1},
        headers=feed_headers,
    )
    rows = response.json()["rows"]
    _check(
        [(row["entity_id"], row["payload"]) for row in rows]
        == [(str(user_id), user["payload"] if user else None)],
        "the snapshot has the user as the feed gives it",
        response,
    )
    response = client.get("/analytics/snapshot/nothing", headers=feed_headers)
    _check(
        _code(response) == answers.entity_unknown.code,
        "an unknown entity is refused",
        response,
    )

    max_size = config.analytics_change_feed.page.max_size
    for limit in [0, max_size + 1]:
        response = client.get(
            "/analytics/changes",
            params={"after": last, "limit": limit},
            headers=feed_headers,
        )
        _check(
            _code(response) == answers.page_size_invalid.code,
            f"a page size of {limit} is refused",
            response,
        )

    response = client.post(
        "/analytics/changes/acknowledge",
        json={"through": last + 1000},
        headers=feed_headers,
    )
    _check(
        _code(response) == answers.sequence_ahead.code,
        "acknowledging past the latest change is refused",
        response,
    )
    response = client.post(
        "/analytics/changes/acknowledge", json={"through": last}, headers=feed_headers
    )
    _check(
        response.status_code == 200 and response.json()["acknowledged_through"] == last,
        "acknowledge the changes read",
        response,
    )
    response = client.get(
        "/analytics/changes", params={"after": last}, headers=feed_headers
    )
    _check(response.status_code == 200, "reading on from there works", response)
    response = client.get(
        "/analytics/changes", params={"after": snapshot_through}, headers=feed_headers
    )
    if config.analytics_change_feed.retention.acknowledged_keep_seconds == 0:
        _check(
            response.status_code == answers.fell_behind.status
            and _code(response) == answers.fell_behind.code
            and response.json()["error"]["deleted_through"] >= last,
            "acknowledged changes are deleted: reading them again says fell behind",
            response,
        )
    else:
        _check(
            response.status_code == 200,
            "acknowledged changes are kept for acknowledged_keep_seconds",
            response,
        )
    response = client.get(
        "/analytics/changes", params={"after": last + 1000}, headers=feed_headers
    )
    _check(
        _code(response) == answers.sequence_ahead.code,
        "reading past the latest change is refused",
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
    except ConfigError as error:
        print(f"FAILED  {error}")
        return 1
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
