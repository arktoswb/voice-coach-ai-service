# Telemetry

One telemetry format for every repo: the service and its clients send every event in one envelope, with state and event data in one shape. The service defines the format and its own server events. Each client defines its own screens and events, following the format. The source of truth is the `configs/telemetry/` folder of the service. The part below the marker line is generated from it with `uv run telemetry-doc`, and a test fails when the two disagree.

## How an event looks

Every event has three parts next to the envelope:

- `state_before`: the screen the user was on when the event happened, and fields that describe it, such as the player's state and settings. Only client events have state.
- `state_after`: the screen the event led to and its fields, such as the player state after a command. Absent when the event does not change state.
- `event_data`: the event's own fields, defined per event: what it is about, such as the artifact id or the command given.

Every event also has a `level`, like a log line: `debug`, `info`, `success`, `warning` or `error`. It tells a person reading a session what to look at, and gives the event its color there. See "Levels" below.

## Client screens and events

Clients look and work differently, so each client owns its screens and events. Adding one needs no change in the service.

- Each client keeps the closed list of its screens and events in its own config, in the same shape as the server events below: each event has a name, a description, its level and its own typed `event_data` fields, plus the screens its state may be on. Each screen lists the fields that describe its state. It checks its own events against that list in its tests, and generates its own doc from it.
- The service checks only that a client event follows the format (see "Client events" below), and rejects a client event that uses the name of a server event.
- Clients with the same screens or events should use the same names, so analytics can compare them.

The stored record. The service keeps no copy of events: each accepted event goes into the change feed, where analytics reads it, keeps it, and stores an event sent twice with the same `event_id` once. See `API_ANALYTICS.md`.

```json
{
  "event_id": "0b6f1c1e-6a3e-4f5e-9d7c-2f7f6a2a4b10",
  "event": "player_command",
  "emitter": "website",
  "level": "info",
  "time_server": "2026-12-07T09:15:02.481000Z",
  "time_user": "2026-12-07T10:15:02.300000+01:00",
  "user_id": "u_42",
  "session_id": "s_8d2f",
  "client_system": {"client": "website", "device_type": "phone", "os": "ios", "browser": "safari"},
  "client_version": "0.1.0",
  "api_version": "0.1.0",
  "state_before": {"screen": "player", "player_state": "playing", "step_index": 3},
  "state_after": {"screen": "player", "player_state": "paused", "step_index": 3},
  "event_data": {"artifact_id": "a_7", "command": "pause", "input": "voice", "heard_text": "pause"}
}
```

## Sending events: POST /telemetry/events

A client sends the events it emits in batches. The usual `X-API-Version` and `X-Client-Version` headers apply. Each event carries the envelope fields below that a client must or may send, and never the ones the service sets: the service sets `emitter`, `time_server`, `client_version` and `api_version` itself.

```http
POST /telemetry/events
X-API-Version: 0.1.0
X-Client-Version: 0.1.0
Content-Type: application/json

{
  "events": [
    {
      "event_id": "0b6f1c1e-6a3e-4f5e-9d7c-2f7f6a2a4b10",
      "event": "player_command",
      "level": "info",
      "client_system": {"client": "website", "device_type": "phone", "os": "ios", "browser": "safari"},
      "time_user": "2026-12-07T10:15:02.300+01:00",
      "session_id": "s_8d2f",
      "user_id": "u_42",
      "state_before": {"screen": "player", "player_state": "playing", "step_index": 3},
      "state_after": {"screen": "player", "player_state": "paused", "step_index": 3},
      "event_data": {"artifact_id": "a_7", "command": "pause", "input": "voice", "heard_text": "pause"}
    },
    {
      "event_id": "5d1e7a52-0c55-4f0e-8a51-3a8f0f0f9c21",
      "event": "screen_viewed",
      "client_system": {"client": "website"},
      "time_user": "2026-12-07T10:15:04.000+01:00",
      "session_id": "s_8d2f",
      "user_id": "u_42",
      "state_after": {"artifact_id": "a_7"}
    }
  ]
}
```

Each event is checked on its own. Valid events are stored even when others in the batch are rejected. The answer is `200` when every event was accepted and `422` when any was rejected:

```json
{
  "accepted": ["0b6f1c1e-6a3e-4f5e-9d7c-2f7f6a2a4b10"],
  "rejected": [
    {
      "index": 1,
      "event_id": "5d1e7a52-0c55-4f0e-8a51-3a8f0f0f9c21",
      "errors": ["state_after.screen is required"]
    }
  ]
}
```

Do not resend after either answer: accepted events are stored, and rejected ones never will be. A rejected event is a bug in the client. Resend only when the request itself failed, with the same `event_id`s, so duplicates can be dropped.

More events in one request than the config allows: `413`, code `telemetry_too_many_events`.

Until the service has login sessions, the client sends `user_id`. With sessions, the service will take it from the session.

## Server events

The service emits its own events while it handles a request. They must be one of the server events below, with that event's `event_data` fields. An event is added to the list together with the server code that emits it. It takes `client_system`, `session_id` and `time_user` from the request headers listed below, so clients send those on every API call. A server event that does not match the config is a bug in the service and fails loudly.

## Rejected events are logged

A rejected event is a bug, in a client or in the config, so both sides log it as an error:

- Service: one ERROR log line per rejected client event, with the event name, index, `event_id`, client version, API version and the reasons. A server event that does not match raises `TelemetryError`; the request fails with 500 and the server logs the traceback.
- Client: logs each entry of `rejected` as an error in its own log, with the reasons.

These repos only write logs. A real project ships them to an error tracker such as Sentry, which by default turns ERROR logs and unhandled exceptions into issues, and lets a triage bot sort them. The log levels above are chosen for that.

## Mapping to a third-party analytics tool later

The analytics in this project is built for small data. A real product would also send these events to a third-party tool such as Amplitude, Mixpanel, PostHog or Google Analytics. The contract is made so that this is a forwarding job, not a redesign:

- `event` becomes the tool's event name as it is. Names are short snake_case and stable, which every tool accepts.
- `user_id` becomes the tool's user id (identify call). `session_id` becomes its session id where the tool lets you set one.
- `time_user` becomes the event time. Keep `time_server` as a property for clock skew checks.
- `event_id` becomes the tool's deduplication id (insert id), so retries do not double count.
- `state_before`, `state_after` and `event_data` are flat, so they become event properties with a prefix: `before_screen`, `after_player_state`, `artifact_id`. Prefix only the state parts and keep `event_data` fields as they are.
- `client_system` becomes the tool's device and platform properties where it has them (device type, OS, browser, screen size, language), and properties with a `client_` prefix otherwise.
- `client_version`, `api_version` and `emitter` become properties on every event, or super properties where the tool has them.
- A client's screen view event can also be sent as the tool's own screen or page view event.
- Properties stay within the usual tool limits: events have few fields, at most the limit below. Long text fields such as `prompt` may need to be cut to the tool's limit on property length.
- Forward from one place, the analytics store, which holds both server and client events. The tool's tracking plan can be generated from the server events and each client's own list, the same way as this doc.

<!-- BEGIN GENERATED: uv run telemetry-doc. Do not edit this part. -->

## Rules

- Each fact is emitted once. What passes through the service (users, settings, artifacts, AI tasks, Session Log, feedback) is emitted by the server; clients do not repeat it.
- Clients emit what only they see: screens, clicks, the coach player, voice commands, client errors.
- Each client keeps the closed list of its own screens and events in its own config, and checks its events against it. The service checks only that a client event follows the format, and that it does not use the name of a server event.
- Clients with the same screens or events should use the same names, so analytics can compare them.
- A change to the server events that stored events no longer match, such as a rename, a removal or a new required field, comes with a script in scripts/user_data_migration/ that updates the stored events, and a matching script in the analytics repo that updates its copy. A client that changes its own events does the same.
- Released clients keep sending the events they were built with. A change to the format that would reject them needs a version-aware answer: accept the old form and convert it on ingest, or deprecate it by the rules in configs/versions.json.
- Agent calls are not telemetry events. The agent call log records them.

## Emitters

- `server`: This service, while handling a request. Takes the client system, session id and user time from the request headers.
- `website`: The web client. Sends its events to POST /telemetry/events.

## Levels

How much an event matters to someone reading a list of events, as a log level. Every event has one. Each emitter's catalog gives its own events theirs, and a view that colors events by level uses the colors here, where normal is the view's usual text. default is the level of an event whose client sent none, as clients built for API 0.1.1 do.

- `debug` (gray). Detail that matters only when looking closely, such as a click or a closed window.
- `info` (normal). What the user or the service did. The default.
- `success` (green). Heavy work is done: an agent's output, or new audio.
- `warning` (orange). Something a reader should notice, and that is no failure of the app: a microphone that is blocked, a deleted account.
- `error` (red). Something failed.

## Envelope

- `event_id` (UUID). Made by the emitter. Unique per event, so a resent event can be dropped as a duplicate. From clients: a client must send it, not null. In the stored record: never null.
- `event` (event name). The event's name: one of the server events below, or one of the client's own events. From clients: a client must send it, not null. In the stored record: never null.
- `emitter` (emitter name). Who emitted the event. The service sets server for its own events and client_system.client for events it receives. From clients: the service sets it, a client never sends it. In the stored record: never null.
- `level` (level name). How much the event matters to a reader: one of the levels below. The service sets the default level when the client sends none. From clients: a client may send it, or null. In the stored record: never null.
- `time_server` (datetime, UTC). Set by the service when it emits or receives the event. From clients: the service sets it, a client never sends it. In the stored record: never null.
- `time_user` (datetime with UTC offset). The user's local time when the event happened, from the user's device. Server events take it from the X-Client-Time header and are null without it. From clients: a client must send it, not null. In the stored record: may be null.
- `user_id` (string). The logged-in user. Null before login. From clients: a client may send it, or null. In the stored record: may be null.
- `session_id` (string). One visit: made by the client when the user opens it, and kept until it is closed. A web client keeps it across page refreshes in the same tab. Not the login session. Server events take it from the X-Session-Id header and are null without it. From clients: a client must send it, not null. In the stored record: may be null.
- `client_system` (object). The client the event comes from and the system it runs on. client, the name of a client emitter, is required. The other keys are optional, from the client system fields below; each client's own config picks which of them it collects. Server events take it from the X-Client-System header, as JSON, and are null when it is absent or does not match. From clients: a client must send it, not null. In the stored record: may be null.
- `client_version` (string). The client's own version. The service takes it from the X-Client-Version header. From clients: the service sets it, a client never sends it. In the stored record: may be null.
- `api_version` (MAJOR.MINOR.PATCH). The API version the client was built against. The service takes it from the X-API-Version header. From clients: the service sets it, a client never sends it. In the stored record: never null.

## Request headers

Clients send these on every API call, next to `X-API-Version` and `X-Client-Version`. Server events take their envelope from them.

- `X-Client-System`: `client_system`, as JSON
- `X-Session-Id`: `session_id`
- `X-Client-Time`: `time_user`

## Client system fields

Optional keys of client_system, next to the required client. Each client's own config picks which of them it collects.

- `device_type` (enum: `desktop`, `phone`, `tablet`). The kind of device.
- `device_model` (string). The device model, where the client can read it.
- `os` (enum: `windows`, `macos`, `linux`, `chromeos`, `ios`, `android`, `other`). The operating system. iPadOS counts as ios.
- `os_version` (string). The operating system's version.
- `browser` (enum: `chrome`, `safari`, `firefox`, `edge`, `samsung_internet`, `opera`, `other`). The browser, for a web client. Browsers built on another engine count as themselves when the client can tell, otherwise as other.
- `browser_version` (string). The browser's version.
- `language` (string). The user's preferred language as a BCP 47 tag, such as en-US.
- `screen_width` (integer). Screen width in CSS pixels or points.
- `screen_height` (integer). Screen height in CSS pixels or points.

## Client events

Each client keeps the closed list of its own screens and events in its own config. The service checks only the format:

- `event`, field names and screen names match `^[a-z][a-z0-9]*(_[a-z0-9]+)*$`.
- The name is not one of the server events below.
- `state_before` and `state_after` are absent or objects with `screen`, the name of the client's screen.
- `state_before`, `state_after` and `event_data` are flat objects, at most 30 fields each. A value is a string of at most 10000 characters, a number or a boolean.

## Server events

The closed list of events the server emits. An event is added here when the server code that emits it is written. Each event defines its own event_data fields and its level, from the levels of contract.json. level_by gives another level for some values of one enum field, such as error for a task that failed. Server events have no state: the server has no screen.

Strings are at most 200 characters unless the field says otherwise. Integers are 0 or more.

### `user_registered`

A new user was created by typing a name, and logged in. Not followed by user_logged_in.

- `level`: `info`
- `user_id`: required
- `event_data`:
  - No fields.

### `user_logged_in`

An existing user logged in.

- `level`: `info`
- `user_id`: required
- `event_data`:
  - No fields.

### `user_logged_out`

The user logged out.

- `level`: `info`
- `user_id`: required
- `event_data`:
  - No fields.

### `user_deleted`

The user deleted their account, with their artifacts and Session Log. No artifact_deleted or session_log_deleted is sent for those. Events of a task that was still running can follow.

- `level`: `warning`
- `user_id`: required
- `event_data`:
  - No fields.

### `settings_changed`

The user saved settings that differ from the ones before. event_data holds all settings before and after.

- `level`: `info`
- `user_id`: required
- `event_data`:
  - `theme_before` (string). A color theme's id, before the change. Required.
  - `theme_after` (string). A color theme's id, after the change. Required.
  - `voice_id_before` (string). A coach voice's id, from configs/content/coach_voices.json, before the change. Required.
  - `voice_id_after` (string). A coach voice's id, from configs/content/coach_voices.json, after the change. Required.

### `artifact_created`

An artifact was saved for the first time.

- `level`: `info`
- `user_id`: required
- `event_data`:
  - `artifact_id` (string). An artifact's id. Required.
  - `title` (string, at most 1000 characters). The artifact's title, so the event reads well after the artifact is renamed or deleted. Required.
  - `origin` (enum: `manual`, `ai`). Who wrote the change: manual is the user, by hand; ai is an agent, in a create or remake task. Required.
  - `step_count` (integer). Number of steps in the artifact. Required.
  - `task_id` (string). The create or remake task that wrote the change. Set when origin is ai. Optional.

### `artifact_updated`

An artifact's content was changed by hand, by a remake or by undo: changed and changes say how. Not sent when a save changes nothing, nor for an image a step media task put on a step, which step_media_finished tells.

- `level`: `info`
- `user_id`: required
- `event_data`:
  - `artifact_id` (string). An artifact's id. Required.
  - `title` (string, at most 1000 characters). The artifact's title, after the change. Required.
  - `origin` (enum: `manual`, `ai`, `undo`). Who wrote the change: manual is the user, by hand; ai is an agent, in a remake task; undo is the user undoing a change. Required.
  - `changed` (string). The parts changed, separated by commas: title, description, step_kind, playlist, steps_moved, steps_edited, steps_added, steps_removed, remake_placeholders. Required.
  - `changes` (string, at most 2000 characters). What changed, for people to read, such as: moved step 3 "Plank" to 1; shuffle on. Steps count from 1. A long list is cut, and ends with how many more changes there are. Not for code to read: content_before and content_after hold the change itself. Required.
  - `content_before` (object). The document's fields that changed, each whole and as before the change, in the format of COACH_ARTIFACT_SCHEMA.md: some of title, description, step_kind, steps, playlist and remake_placeholders. Laid over the document after the change, they give the one before. Required.
  - `content_after` (object). The same fields as after the change. Laid over the document before the change, they give the one after, so a replay can show each change without comparing steps. Required.
  - `step_count_before` (integer). Number of steps in the artifact, before the change. Required.
  - `step_count_after` (integer). Number of steps in the artifact, after the change. Required.
  - `undone_origin` (enum: `manual`, `ai`). Who made the change undone: manual is an edit by hand, ai a remake or an image an agent drew. Set when origin is undo. Optional.
  - `task_id` (string). The remake task that wrote the change, when origin is ai. When origin is undo, the remake or step media task whose change was undone. Optional.

### `artifact_deleted`

An artifact was deleted: by the user, or by undoing the remake that saved it as new.

- `level`: `info`
- `user_id`: required
- `event_data`:
  - `artifact_id` (string). An artifact's id. Required.
  - `title` (string, at most 1000 characters). The artifact's title, so the event reads well after the artifact is renamed or deleted. Required.
  - `origin` (enum: `manual`, `undo`). manual: the user deleted it. undo: the user undid the remake that saved it as new. Required.
  - `undone_origin` (enum: `manual`, `ai`). Who made the change undone: manual is an edit by hand, ai a remake or an image an agent drew. Set when origin is undo. Optional.
  - `task_id` (string). The remake task whose change was undone. Set when origin is undo. Optional.

### `artifact_ai_access_changed`

The user turned the AI permission of an artifact on or off. ai_can_read is the new value. Not sent when the value stays the same.

- `level`: `info`
- `user_id`: required
- `event_data`:
  - `artifact_id` (string). An artifact's id. Required.
  - `title` (string, at most 1000 characters). The artifact's title, so the event reads well after the artifact is renamed or deleted. Required.
  - `ai_can_read` (boolean). Whether AI may read the artifact when it creates or remakes another one. On a change, the new value. Required.

### `create_requested`

The user asked AI to create an artifact. The task starts.

- `level`: `info`
- `user_id`: required
- `event_data`:
  - `task_id` (string). A create or remake task's id. Required.
  - `prompt` (string, at most 10000 characters). The request the user typed for AI to create or remake an artifact. Required.
  - `context_artifact_count` (integer). Number of the user's artifacts with AI permission on that the agent was given. Required.

### `create_finished`

A create task ended. On success, artifact_id is the new artifact.

- `level`: `success`, or `error` when `task_status` is `failed`
- `user_id`: required
- `event_data`:
  - `task_id` (string). A create or remake task's id. Required.
  - `task_status` (enum: `succeeded`, `failed`). How a create or remake task ended. Required.
  - `duration_ms` (integer). Duration in milliseconds. Required.
  - `artifact_id` (string). An artifact's id. Optional.
  - `error_code` (string). A short machine-readable error code. Optional.
  - `error_message` (string, at most 1000 characters). A human-readable error message. Optional.
  - `agent_call_id` (string). The agent_calls row of the agent call that wrote the artifact, for joining with the agent logs. Set when the agent was called. Optional.
  - `repair_count` (integer). Number of repairs made to the agent's answer before it was saved. Set when the agent answered. Optional.

### `remake_requested`

The user asked AI to remake an open artifact. A task starts. Not sent when a remake of the same artifact is already running.

- `level`: `info`
- `user_id`: required
- `event_data`:
  - `task_id` (string). A create or remake task's id. Required.
  - `artifact_id` (string). An artifact's id. Required.
  - `prompt` (string, at most 10000 characters). The request the user typed for AI to create or remake an artifact. Required.
  - `context_artifact_count` (integer). Number of the user's artifacts with AI permission on that the agent was given. Required.

### `remake_finished`

A remake task ended. On success, the artifact was replaced, or a new artifact was saved and the remade one kept unchanged.

- `level`: `success`, or `error` when `task_status` is `failed`
- `user_id`: required
- `event_data`:
  - `task_id` (string). A create or remake task's id. Required.
  - `artifact_id` (string). The artifact the user asked to remake. Required.
  - `task_status` (enum: `succeeded`, `failed`). How a create or remake task ended. Required.
  - `duration_ms` (integer). Duration in milliseconds. Required.
  - `error_code` (string). A short machine-readable error code. Optional.
  - `error_message` (string, at most 1000 characters). A human-readable error message. Optional.
  - `agent_call_id` (string). The agent_calls row of the agent call that wrote the artifact, for joining with the agent logs. Set when the agent was called. Optional.
  - `repair_count` (integer). Number of repairs made to the agent's answer before it was saved. Set when the agent answered. Optional.
  - `new_artifact_id` (string). The new artifact, when the request no longer fit the remade one and the remake was saved as new. Optional.

### `step_media_requested`

The user asked AI to draw a step. A task starts. Not sent when one for the same step is already running.

- `level`: `info`
- `user_id`: required
- `event_data`:
  - `task_id` (string). A step media task's id. Required.
  - `artifact_id` (string). The artifact the step is in. Required.
  - `step_index` (integer). The step's position, from 0. Required.
  - `step_text` (string, at most 1000 characters). The step's text. Required.
  - `kind` (enum: `image`, `video`). What the user asked for. Required.
  - `reference_source` (enum: `this_artifact`, `other_artifact`, `default`). Where the reference image came from: a step of the same artifact, one of another artifact, or the default images. Required.
  - `reference_id` (string). The reference's image id, or a default image's id. Required.
  - `reference_chosen` (boolean). Whether the client named the reference. False when the service took the first one it offers. Required.

### `step_media_finished`

A step media task ended. On success, the image is on the step; no artifact_updated is sent for it.

- `level`: `success`, or `error` when `task_status` is `failed`
- `user_id`: required
- `event_data`:
  - `task_id` (string). A step media task's id. Required.
  - `artifact_id` (string). The artifact the step is in. Required.
  - `kind` (enum: `image`, `video`). What the user asked for. Required.
  - `task_status` (enum: `succeeded`, `failed`). How the task ended. Required.
  - `duration_ms` (integer). Duration in milliseconds. Required.
  - `media_id` (string). The image drawn. Set when the agent drew one, even if the step had changed meanwhile. Optional.
  - `step_index` (integer). The step the image was put on, from 0: it may have moved since it was asked for. With media_id and kind, it is the step's new media. Set when the task succeeded. Optional.
  - `agent_call_id` (string). The agent_calls row of the agent call. Set when the agent was called. Optional.
  - `error_code` (string). A short machine-readable error code. Optional.
  - `error_message` (string, at most 1000 characters). A human-readable error message. Optional.

### `session_logged`

The user added an entry to the Session Log.

- `level`: `info`
- `user_id`: required
- `event_data`:
  - `session_log_id` (string). A Session Log entry's id. Required.
  - `text` (string, at most 10000 characters). The entry's text. Required.

### `session_log_updated`

The user changed the text of a Session Log entry. Not sent when the text is the same.

- `level`: `info`
- `user_id`: required
- `event_data`:
  - `session_log_id` (string). A Session Log entry's id. Required.
  - `text_before` (string, at most 10000 characters). The entry's text, before the change. Required.
  - `text_after` (string, at most 10000 characters). The entry's text, after the change. Required.

### `session_log_deleted`

The user deleted a Session Log entry.

- `level`: `info`
- `user_id`: required
- `event_data`:
  - `session_log_id` (string). A Session Log entry's id. Required.

### `speech_generated`

The provider made new audio for a text to speech call, which it bills by character. Not sent for audio from the cache, which costs nothing, nor when the call failed: what the coach said is in the client's player events.

- `level`: `success`
- `user_id`: required
- `event_data`:
  - `voice_id` (string). A coach voice's id, from configs/content/coach_voices.json. Required.
  - `character_count` (integer). Number of characters in the text spoken, which the provider bills. Required.

### `feature_request_submitted`

The user sent a feature request.

- `level`: `info`
- `user_id`: required
- `event_data`:
  - `feature_request_id` (string). A feature request's id. Required.
  - `message` (string, at most 10000 characters). The text of a feature request or contact message. Required.

### `contact_message_submitted`

Someone sent a contact message. Also allowed before login, with no user_id then.

- `level`: `info`
- `user_id`: may be null
- `event_data`:
  - `contact_message_id` (string). A contact message's id. Required.
  - `message` (string, at most 10000 characters). The text of a feature request or contact message. Required.

<!-- END GENERATED -->
