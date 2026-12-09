# API for analytics

The analytics service keeps its own DB and never reads this service's DB. It copies the service's tables through a change feed: every write to a table here also writes a change, in the same transaction, and analytics reads the changes in order and applies them to its copy.

Base URL when run locally: `http://127.0.0.1:8000`. Settings are in `configs/system/change_feed.json`.

## Headers

Every call sends:

- `X-API-Version` and `X-Client-Version`, as every client does. See `API_USER.md`.
- `X-Analytics-Key`: the value of `ANALYTICS_API_KEY`, set the same in both repos.

Errors:

- No key set in the service: `503`, code `change_feed_not_configured`.
- Key missing or wrong: `401`, code `analytics_key_invalid`.

## Entities

An entity is a table of the service, by its table name. Every table is fed, so a new table appears in the feed with no change here:

- `users`
- `artifacts`
- `session_logs`
- `feature_requests`
- `contact_messages`
- `agent_calls`
- `telemetry_events`

`GET /analytics/snapshot` lists them. Each row has an integer `id`, which is its `entity_id` in the feed. Ids are never reused for `artifacts` and `session_logs`.

A row, as a change or the snapshot gives it, is every column by name:

- Times are ISO 8601. Columns kept in UTC come with an offset of `+00:00`; `telemetry_events.time_user` keeps the user's offset.
- Columns that hold JSON come parsed: `artifacts.document` and `artifacts.previous_versions`, `session_logs.steps`, `agent_calls.input` and `agent_calls.model_input`, and `telemetry_events.client_system`, `state_before`, `state_after` and `data`. `agent_calls.output` is the provider's raw text, which may not be JSON.
- What each column means is in the models in `app/models/`. The artifact document is in `COACH_ARTIFACT_SCHEMA.md`, telemetry records in `TELEMETRY.md`.

## Changes

A change is one write to one row:

- `sequence`: increases with every change, in commit order, and is never reused.
- `entity`, `entity_id`: the row written.
- `operation`: `upsert` for a new or changed row, `delete` for a deleted one.
- `payload`: the whole row after the write. Null for a delete: remove the row from the copy.
- `time`: when the change was written.

Apply changes in sequence order: an upsert replaces the row in the copy, or adds it; a delete removes it. A row changed several times has one change for each write, and the last one wins.

A delete in the DB that cascades from another row writes a delete for each row it removes. The service has none today.

## The reader's loop

Analytics keeps one number, the sequence of the last change it applied:

1. Read the changes after it: `GET /analytics/changes?after=N`.
2. Apply them, and save the new number in the same transaction of its own DB.
3. Acknowledge them: `POST /analytics/changes/acknowledge`.
4. Repeat while `has_more`, then wait and start again.

The feed has one reader. Acknowledged changes are deleted (see Retention), so a second reader would miss them.

A new copy starts from a snapshot. See "Falling behind".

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
      "entity_id": 7,
      "operation": "upsert",
      "payload": {
        "id": 7,
        "user_id": 3,
        "created_at": "2026-12-09T07:00:00+00:00",
        "updated_at": "2026-12-09T07:05:00+00:00",
        "document": {"schema_version": 1, "title": "Evening yoga", "...": "..."},
        "previous_versions": [{"origin": "manual", "task_id": null, "document": {"...": "..."}}]
      },
      "time": "2026-12-09T07:05:00.120000Z"
    },
    {
      "sequence": 43,
      "entity": "telemetry_events",
      "entity_id": 210,
      "operation": "upsert",
      "payload": {
        "id": 210,
        "event_id": "0b6f1c1e-6a3e-4f5e-9d7c-2f7f6a2a4b10",
        "event": "artifact_updated",
        "emitter": "server",
        "time_server": "2026-12-09T07:05:00.130000+00:00",
        "time_user": "2026-12-09T08:05:00+01:00",
        "user_id": "3",
        "session_id": "s_8d2f",
        "client_system": {"client": "website"},
        "client_version": "0.1.0",
        "api_version": "0.1.0",
        "state_before": null,
        "state_after": null,
        "data": {"artifact_id": "7", "origin": "manual", "step_count_before": 1, "step_count_after": 1}
      },
      "time": "2026-12-09T07:05:00.131000Z"
    },
    {
      "sequence": 44,
      "entity": "artifacts",
      "entity_id": 7,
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
- `after` is past `latest_sequence`, as when the copy is of another DB: `409`, code `change_feed_sequence_ahead`, with `latest_sequence`. Rebuild from the snapshot.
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

`deleted` is how many changes this call deleted. Acknowledging a number at or below one acknowledged before changes nothing.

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
    "message": "Changes after this sequence number were already deleted. Rebuild the copy from the snapshot, then read the feed after its as_of_sequence.",
    "deleted_through": 120
  }
}
```

The reader rebuilds its copy:

1. `GET /analytics/snapshot`, and keep `as_of_sequence`.
2. Empty the copy, then read every page of every entity with `GET /analytics/snapshot/{entity}` into it.
3. Read the feed after `as_of_sequence`, as usual.

A row written while the snapshot is read has a change after `as_of_sequence`, so step 3 sets it right. Apply snapshot rows and changes as upserts, so a row read twice is no problem. Step 3 must start before `max_age_days` pass, or the feed falls behind again.

A new copy, and a copy of a DB that held rows before the feed existed, start the same way. Reading such a DB from `0` answers `410`.

### GET /analytics/snapshot

```json
{
  "as_of_sequence": 120,
  "entities": ["agent_calls", "artifacts", "contact_messages", "feature_requests", "session_logs", "telemetry_events", "users"]
}
```

### GET /analytics/snapshot/{entity}

Query:

- `after_id` (optional, default `0`): the last id of the previous page.
- `limit` (optional): the most rows in the answer. Default and maximum in `page` of the config.

```http
GET /analytics/snapshot/users?after_id=0&limit=2
```

```json
{
  "entity": "users",
  "rows": [
    {"id": 1, "name": "Anna", "name_key": "anna", "created_at": "2026-12-01T09:00:00+00:00", "theme": "black", "voice_id": "Leda"},
    {"id": 2, "name": "Ben", "name_key": "ben", "created_at": "2026-12-02T10:00:00+00:00", "theme": "ocean", "voice_id": "Leda"}
  ],
  "next_after_id": 2,
  "has_more": true
}
```

Rows come by id. Read the next page with `after_id` set to `next_after_id` while `has_more`.

Errors:

- Unknown entity: `404`, code `change_feed_entity_unknown`.
- `limit` below 1 or over the maximum: `422`, code `change_feed_page_size_invalid`.

## Changing the tables

A migration that changes a table changes the rows the feed sends from then on. Changes written before it keep the old form. When analytics needs the new form for every row, it rebuilds from the snapshot. A migration that rewrites rows, such as one in `scripts/user_data_migration/`, writes changes for them like any other write, or says in its notes that analytics must rebuild.

Writes made outside the service, such as SQL typed by hand, write no changes. Rebuild analytics from the snapshot after one.
