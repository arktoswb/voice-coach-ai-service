# API for analytics

The analytics service keeps its own DB and never reads this service's DB. This service feeds it the changes to analytics data: when a service writes an analytics entity, such as an artifact, it also writes a change in the same transaction. Telemetry events go through the feed too, and the service keeps no other copy of them. Analytics reads only the changes since its last read and applies them to its current snapshot. Every change has a time, so analytics can also keep historical snapshots, such as one per day, that later changes do not touch: deleting an artifact today takes it out of the current snapshot, and yesterday's counts keep it.

Base URL when run locally: `http://127.0.0.1:8000`. Settings are in `configs/system/analytics_change_feed.json`.

## Headers

Every call sends:

- `X-API-Version` and `X-Client-Version`, as every client does. See `API_USER.md`.
- `X-Analytics-Key`: the value of `ANALYTICS_API_KEY`, set the same in both repos.

Errors:

- No key set in the service: `503`, code `change_feed_not_configured`.
- Key missing or wrong: `401`, code `analytics_key_invalid`.

## Entities

The entities and the fields analytics gets are listed in `entities` of `configs/system/analytics_change_feed.json`. Each is a table of the service and some of its columns. Columns left out never reach analytics, such as the casefolded user name or the artifact changes kept to undo, and a write that changes only those writes no change. Today:

- `users`: `created_at`, `name`, `theme`, `voice_id`.
- `artifacts`: `user_id`, `created_at`, `updated_at`, `document`.
- `session_logs`: `user_id`, `created_at`, `updated_at`, `text`.
- `feature_requests`: `created_at`, `user_id`, `message`.
- `contact_messages`: `created_at`, `user_id`, `name`, `email`, `message`.
- `agent_calls`: every column of the agent call log.

`GET /analytics/snapshot` lists them. Each is identified by its `entity_id`: the row's id, as a string. Ids are never reused for `users`, `artifacts` and `session_logs`.

A payload holds the entity's fields, in the config's order:

- Times are ISO 8601, with an offset of `+00:00`.
- Columns that hold JSON come parsed: `artifacts.document`, `agent_calls.input` and `agent_calls.model_input`. `agent_calls.output` is the provider's raw text, which may not be JSON. For the agents that draw, `generate_step_image` and `generate_step_video`, it is `{"media_id", "kind"}`; the image or video is at `GET /media/{media_id}` of the service for as long as it is kept, and is not in the feed.
- What each field means is in the models in `app/models/`. The artifact document is in `COACH_ARTIFACT_SCHEMA.md`, telemetry records in `TELEMETRY.md`.

## Telemetry events

Each accepted telemetry event, from the server or a client, is one change:

- `entity`: `telemetry_events`, as `telemetry.entity` in the config names it.
- `entity_id`: the event's `event_id`.
- `operation`: always `telemetry_event`. Events are never changed or deleted.
- `payload`: the stored record of `TELEMETRY.md`. `time_user` keeps the user's UTC offset.

The service keeps no other copy: analytics is where events are kept. Store an event once by its `event_id`, and skip it if it is already stored: a client that resends a batch after a failed request sends the same `event_id` again, and the first one received is the one to keep.

Events have no snapshot. An event deleted from the feed before analytics read it, because analytics fell behind `max_age_days`, is lost.

## Changes

A change is one write that changed analytics data of one entity:

- `sequence`: increases with every change, in commit order, and is never reused.
- `entity`, `entity_id`: the entity written. `entity_id` is a string: a row's id, or a telemetry event's `event_id`.
- `operation`: `upsert` for a new or changed entity, `delete` for a deleted one, `telemetry_event` for a telemetry event (see above).
- `payload`: the entity's fields after the write. Null for a delete.
- `time`: when the change was written. Use it to place the change in historical snapshots.

Apply changes in sequence order to the current snapshot: an upsert replaces the entity, or adds it; a delete removes it. An entity changed several times has one change for each write, and the last one wins. Historical snapshots already frozen are not changed by later changes, deletes included: a past day's counts stay as they were.

Deleting a user writes, in one transaction, a `delete` for the user and for each of their artifacts and Session Log entries, and an `upsert` with `user_id` null for each of their feature requests, contact messages and agent calls, which stay.

## The reader's loop

Analytics keeps one number, the sequence of the last change it applied:

1. Read the changes after it: `GET /analytics/changes?after=N`.
2. Apply them, and save the new number in the same transaction of its own DB.
3. Acknowledge them: `POST /analytics/changes/acknowledge`.
4. Repeat while `has_more`, then wait and start again.

The feed has one reader. Acknowledged changes are deleted (see Retention), so a second reader would miss them.

A new analytics DB starts from a snapshot. See "Falling behind".

### GET /analytics/changes

Query:

- `after` (required): the sequence of the last change the reader has. `0` before any.
- `limit` (optional): the most changes in the answer. Default and maximum in `page` of the config.

```http
GET /analytics/changes?after=41&limit=3
X-API-Version: 0.1.0
X-Client-Version: 0.1.0
X-Analytics-Key: ...
```

```json
{
  "changes": [
    {
      "sequence": 42,
      "entity": "artifacts",
      "entity_id": "7",
      "operation": "upsert",
      "payload": {
        "user_id": 3,
        "created_at": "2026-12-09T07:00:00+00:00",
        "updated_at": "2026-12-09T07:05:00+00:00",
        "document": {"schema_version": 1, "title": "Evening yoga", "...": "..."}
      },
      "time": "2026-12-09T07:05:00.120000Z"
    },
    {
      "sequence": 43,
      "entity": "telemetry_events",
      "entity_id": "0b6f1c1e-6a3e-4f5e-9d7c-2f7f6a2a4b10",
      "operation": "telemetry_event",
      "payload": {
        "event_id": "0b6f1c1e-6a3e-4f5e-9d7c-2f7f6a2a4b10",
        "event": "artifact_updated",
        "emitter": "server",
        "level": "info",
        "time_server": "2026-12-09T07:05:00.130000Z",
        "time_user": "2026-12-09T08:05:00+01:00",
        "user_id": "3",
        "session_id": "s_8d2f",
        "client_system": {"client": "website"},
        "client_version": "0.1.0",
        "api_version": "0.1.0",
        "state_before": null,
        "state_after": null,
        "event_data": {"artifact_id": "7", "title": "Evening yoga", "origin": "manual", "changed": "title", "changes": "title \"Yoga\" to \"Evening yoga\"", "content_before": {"title": "Yoga"}, "content_after": {"title": "Evening yoga"}, "step_count_before": 1, "step_count_after": 1}
      },
      "time": "2026-12-09T07:05:00.131000Z"
    },
    {
      "sequence": 44,
      "entity": "artifacts",
      "entity_id": "7",
      "operation": "delete",
      "payload": null,
      "time": "2026-12-09T07:06:00.000000Z"
    }
  ],
  "next_after": 44,
  "has_more": true,
  "latest_sequence": 51
}
```

- `next_after`: the `after` of the next read, the last change's sequence. The same `after` when there are none.
- `has_more`: more changes wait after this page.
- `latest_sequence`: the newest sequence given out, to show how far behind the reader is.

Errors:

- `after` is below changes already deleted: `410`, code `change_feed_fell_behind`, with `deleted_through`, the highest deleted sequence. See "Falling behind".
- `after` is past `latest_sequence`, as when the analytics DB was filled from another service DB: `409`, code `change_feed_sequence_ahead`, with `latest_sequence`. Rebuild from the snapshot.
- `limit` below 1 or over the maximum: `422`, code `change_feed_page_size_invalid`, with `max_size`.

### POST /analytics/changes/acknowledge

Say the changes up to `through` are applied. They may be deleted from then on.

```http
POST /analytics/changes/acknowledge

{"through": 44}
```

```json
{"acknowledged_through": 44, "deleted": 3}
```

`acknowledged_through` is the stored checkpoint, which never goes down: acknowledging a number at or below one acknowledged before changes nothing, and the answer gives the higher number. `deleted` is how many changes this call deleted.

Errors:

- `through` past the latest sequence: `409`, code `change_feed_sequence_ahead`, with `latest_sequence`.

## Retention

Set in `retention` of the config:

- An acknowledged change is deleted once it is older than `acknowledged_keep_seconds`. At `0` it is deleted on acknowledgement.
- Any change older than `max_age_days` is deleted, acknowledged or not, so user data does not stay in the feed past the retention policy, even when analytics stops reading.
- The service deletes on each acknowledgement and every `prune_interval_seconds`. Deleting unacknowledged changes is logged at `expired_log_level`.

## Falling behind

The reader fell behind when changes after its number were deleted before it read them: it stopped for longer than `max_age_days`, or it lost its own state after acknowledging. Then `GET /analytics/changes` answers `410`:

```json
{
  "error": {
    "code": "change_feed_fell_behind",
    "message": "Changes after this sequence number were already deleted. Rebuild the current snapshot from the snapshot endpoints, then read the feed after the deleted_through they give.",
    "deleted_through": 120
  }
}
```

The reader rebuilds its current snapshot:

1. `GET /analytics/snapshot`, and keep `snapshot_through` and `deleted_through`.
2. Empty the current snapshot, then read every page of every entity with `GET /analytics/snapshot/{entity}` into it.
3. Read the feed after `deleted_through`, and acknowledge as usual. Store every `telemetry_event`, once per `event_id`. Apply an `upsert` or `delete` only when its sequence is above `snapshot_through`: the snapshot already holds the entities up to there.

Telemetry events have no snapshot, so step 3 reads after `deleted_through`, not after `snapshot_through`: otherwise the events still in the feed at or below `snapshot_through` would be skipped. An entity written while the snapshot is read has a change after `snapshot_through`, so step 3 sets it right. Apply snapshot rows and changes as upserts, so an entity read twice is no problem. Step 3 must start before `max_age_days` pass, or the feed falls behind again.

The snapshot is the state now, and has no telemetry events. Historical snapshots analytics froze before stay as they are. The changes it missed are gone, events included, so the days it missed cannot be rebuilt exactly.

A new analytics DB, and one for a service DB that held rows before the feed existed, start the same way. Reading such a DB from `0` answers `410`.

### GET /analytics/snapshot

- `snapshot_through`: the snapshot includes every change through this sequence.
- `deleted_through`: changes through this sequence are deleted, as in the `410` answer. Read the feed after it once the snapshot is copied. At most `snapshot_through`.

```json
{
  "snapshot_through": 151,
  "deleted_through": 120,
  "entities": ["users", "artifacts", "session_logs", "feature_requests", "contact_messages", "agent_calls"]
}
```

### GET /analytics/snapshot/{entity}

Query:

- `after_id` (optional, default `0`): the last id of the previous page.
- `limit` (optional): the most rows in the answer. Default and maximum in `page` of the config.
- `user_id` (optional, since API 0.2.0): only this user's rows, for an entity that has `user_id` in its fields, such as `artifacts` and `session_logs`. Paging is the same. A user with no rows, or a deleted one, gets an empty page.

```http
GET /analytics/snapshot/users?after_id=0&limit=2
```

```json
{
  "entity": "users",
  "rows": [
    {"entity_id": "1", "payload": {"created_at": "2026-12-01T09:00:00+00:00", "name": "Anna", "theme": "black", "voice_id": "Leda"}},
    {"entity_id": "2", "payload": {"created_at": "2026-12-02T10:00:00+00:00", "name": "Ben", "theme": "ocean", "voice_id": "Leda"}}
  ],
  "next_after_id": 2,
  "has_more": true
}
```

Each row is an entity as it is now, with its payload as changes give it. Rows come by id. Read the next page with `after_id` set to `next_after_id` while `has_more`, and the same `user_id` when one is given.

One user's rows are for showing that user's content on demand, such as in a session replay, without storing it in analytics:

```http
GET /analytics/snapshot/artifacts?user_id=3
```

Errors:

- Unknown entity: `404`, code `change_feed_entity_unknown`.
- `limit` below 1 or over the maximum: `422`, code `change_feed_page_size_invalid`.
- `user_id` given for an entity without `user_id` in its fields, such as `users`: `422`, code `change_feed_entity_has_no_user`.

## Changing entities

Adding an entity or a field is a change to `configs/system/analytics_change_feed.json`, plus the services that write the entity recording its changes. Changes written before keep the old fields; when analytics needs the new ones for every entity, it rebuilds its current snapshot. A script in `scripts/user_data_migration/` that rewrites analytics fields records changes for them like any other write, or says in its notes that analytics must rebuild.

Writes made outside the service, such as SQL typed by hand, write no changes. Rebuild analytics from the snapshot after one.
