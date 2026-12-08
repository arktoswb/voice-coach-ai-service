# Telemetry

One telemetry contract for every repo: the service and its clients emit only the events listed here, in one envelope. The source of truth is the `configs/telemetry/` folder of the service: the contract, one file per screen, the data fields and the events. The catalog below is generated from it with `uv run telemetry-doc`, and a test fails when the two disagree.

## How an event looks

Every event has three parts next to the envelope:

- `state_before`: the screen the user was on when the event happened, and the fields that describe it, such as the player's state and settings. Only client events have state.
- `state_after`: the screen the event led to and its fields, such as the player state after a command. Absent when the event does not change state.
- `data`: what the event is about, such as the artifact id or the command given.

A state holds `screen`, the logical screen, and optionally `client_screen`, the client's own name for its view. It may hold any field of its screen, and must hold the ones the event requires. `data` may hold only the data fields the event lists. Anything else is rejected.

The stored record, as the service keeps it:

```json
{
  "event_id": "0b6f1c1e-6a3e-4f5e-9d7c-2f7f6a2a4b10",
  "event": "player_command",
  "emitter": "website",
  "time_server": "2026-12-07T09:15:02.481000Z",
  "time_user": "2026-12-07T10:15:02.300000+01:00",
  "user_id": "u_42",
  "session_id": "s_8d2f",
  "client_system": {"client": "website", "device_type": "phone", "os": "ios", "browser": "safari"},
  "client_version": "0.1.0",
  "api_version": "0.1.0",
  "state_before": {"screen": "player", "client_screen": "player_fullscreen", "player_state": "playing", "step_index": 3},
  "state_after": {"screen": "player", "player_state": "paused", "step_index": 3},
  "data": {"artifact_id": "a_7", "command": "pause", "input": "voice", "heard_text": "pause"}
}
```

## Sending events: POST /telemetry/events

A client sends the events it emits in batches. The usual `X-API-Version` and `X-Client-Version` headers apply. Each event carries the envelope fields marked "from client" required or optional below, and never the ones marked never: the service sets `emitter`, `time_server`, `client_version` and `api_version` itself.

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
      "client_system": {"client": "website", "device_type": "phone", "os": "ios", "browser": "safari"},
      "time_user": "2026-12-07T10:15:02.300+01:00",
      "session_id": "s_8d2f",
      "user_id": "u_42",
      "state_before": {"screen": "player", "player_state": "playing", "step_index": 3},
      "state_after": {"screen": "player", "player_state": "paused", "step_index": 3},
      "data": {"artifact_id": "a_7", "command": "pause", "input": "voice", "heard_text": "pause"}
    },
    {
      "event_id": "5d1e7a52-0c55-4f0e-8a51-3a8f0f0f9c21",
      "event": "button_clicked",
      "client_system": {"client": "website"},
      "time_user": "2026-12-07T10:15:04.000+01:00",
      "session_id": "s_8d2f",
      "user_id": "u_42"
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
      "errors": ["unknown event 'button_clicked'"]
    }
  ]
}
```

Do not resend after either answer: accepted events are stored, and rejected ones never will be. A rejected event is a bug in the client. Resend only when the request itself failed, with the same `event_id`s, so duplicates can be dropped.

More events in one request than the config allows: `413`, code `telemetry_too_many_events`.

Until the service has login sessions, the client sends `user_id`. With sessions, the service will take it from the session.

## Server events

The service emits its own events while it handles a request, through the same check. It takes `client_system`, `session_id` and `time_user` from the request headers listed below, so clients send those on every API call. A server event that does not match the config is a bug in the service and fails loudly.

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
- `state_before`, `state_after` and `data` are flat, so they become event properties with a prefix: `before_screen`, `after_player_state`, `artifact_id`. Prefix only the state parts and keep data fields as they are.
- `client_system` becomes the tool's device and platform properties where it has them (device type, OS, browser, screen size, language), and properties with a `client_` prefix otherwise.
- `client_version`, `api_version` and `emitter` become properties on every event, or super properties where the tool has them.
- `screen_viewed` can also be sent as the tool's own screen or page view event.
- Properties stay within the usual tool limits: no event has more than a few fields. Long text fields such as `prompt` may need to be cut to the tool's limit on property length.
- Forward from one place, the service's store, which holds both server and client events. The closed list means the tool's tracking plan can be generated from `configs/telemetry/` the same way as this doc.

<!-- BEGIN GENERATED: uv run telemetry-doc. Do not edit by hand. -->

## Rules

- Each fact is emitted once. What passes through the service (users, settings, artifacts, AI tasks, Session Log, feedback) is emitted by the server; clients do not repeat it.
- Clients emit what only they see: screens, clicks, the coach player, voice commands, client errors.
- New events, fields, screens and enum values may be added at any time.
- A change to the catalog that existing events no longer match, such as a rename, a removal or a new required field, comes with a script in scripts/user_data_migration/ that updates the stored events, and a matching script in the analytics repo that updates its copy.
- Released clients keep sending the events they were built with. A change that would reject them needs a version-aware answer: accept the old form and convert it on ingest, or deprecate it by the rules in configs/versions.json.
- Agent calls are not telemetry events. The agent call log records them.

## Emitters

- `server`: This service, while handling a request. Takes the client system, session id and user time from the request headers.
- `website`: The web client. Sends its events to POST /telemetry/events.

## Envelope

- `event_id` (UUID; from client: required). Made by the emitter. Unique per event, so a resent event can be dropped as a duplicate.
- `event` (event name; from client: required). One of the events below.
- `emitter` (emitter name; from client: never). Who emitted the event. The service sets server for its own events and client_system.client for events it receives.
- `time_server` (datetime, UTC; from client: never). Set by the service when it emits or receives the event.
- `time_user` (datetime with UTC offset, nullable; from client: required). The user's local time when the event happened, from the user's device. Server events take it from the X-Client-Time header and are null without it.
- `user_id` (string, nullable; from client: optional). The logged-in user. Null before login.
- `session_id` (string, nullable; from client: required). One visit: made by the client when the user opens it, and kept until it is closed. A web client keeps it across page refreshes in the same tab. Not the login session. Server events take it from the X-Session-Id header and are null without it.
- `client_system` (object, nullable; from client: required). The client the event comes from and the system it runs on. client, the name of a client emitter, is required. The other keys are optional, from the client system fields below; each client's own config picks which of them it collects. Server events take it from the X-Client-System header, as JSON, and are null when it is absent or does not match.
- `client_version` (string, nullable; from client: never). The client's own version. The service takes it from the X-Client-Version header.
- `api_version` (MAJOR.MINOR.PATCH; from client: never). The API version the client was built against. The service takes it from the X-API-Version header.

## Request headers

Clients send these on every API call, next to `X-API-Version` and `X-Client-Version`. Server events take their envelope from them.

- `X-Client-System`: `client_system`, as JSON
- `X-Session-Id`: `session_id`
- `X-Client-Time`: `time_user`

## Field types

Strings are at most 200 characters unless the field says otherwise. Integers are 0 or more.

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

## Screens

Logical screens: steps in the product's flow, shared by all clients. Each client maps its own views to them. Where its views do not line up, for example two views that both count as one screen, or one view that shows two screens, the client also sends `client_screen`: its own name for the view, from its own config. The service checks only that it is a string of at most 200 characters.

A state holds `screen`, optionally `client_screen`, and any of the screen's fields below. Each event says which of them it requires.

### Screen `artifact`

One open artifact: its steps, the remake box and the AI permission switch.

- `artifact_id` (string). An artifact's id.
- `step_count` (integer). Number of steps in the artifact.
- `ai_can_read` (boolean). Whether AI may read the artifact when it creates or remakes another one.
- `shuffle` (boolean). Playlist setting: play the steps in shuffled order.
- `random` (boolean). Playlist setting: pick each next step at random.
- `repeat` (boolean). Playlist setting: start again after the last step.

### Screen `artifact_edit`

Manual edit of an artifact's title, steps and settings.

- `artifact_id` (string). An artifact's id.

### Screen `artifact_list`

The user's artifacts. When empty, it shows the example prompts.

- `artifact_count` (integer). Number of artifacts in the list.

### Screen `contact_message`

The contact message form.

No fields.

### Screen `create`

The box where the user describes a new artifact for AI to create.

No fields.

### Screen `feature_request`

The feature request form.

No fields.

### Screen `login`

Pick an existing user or type a name to register.

No fields.

### Screen `player`

The coach player.

- `artifact_id` (string). An artifact's id.
- `step_count` (integer). Number of steps in the artifact.
- `step_index` (integer). Index of the current step, from 0.
- `player_state` (enum: `playing`, `paused`). Whether the coach player is playing or paused.
- `shuffle` (boolean). Playlist setting: play the steps in shuffled order.
- `random` (boolean). Playlist setting: pick each next step at random.
- `repeat` (boolean). Playlist setting: start again after the last step.

### Screen `session_log`

The list of finished coach sessions.

- `session_count` (integer). Number of sessions in the list.

### Screen `settings`

Theme picker and coach voice picker.

- `theme` (string). A color theme's id.
- `voice_id` (string). A coach voice's id from the voice catalog.

## Data fields

Fields an event's data may hold. Each event lists which it requires.

- `artifact_id` (string). An artifact's id.
- `session_log_id` (string). A Session Log row's id.
- `task_id` (string). A create or remake task's id.
- `example_prompt_id` (string). An example prompt's id from the content config.
- `voice_id` (string). A coach voice's id from the voice catalog.
- `step_count` (integer). Number of steps in the artifact.
- `steps_done` (integer). Number of steps finished in a coach session.
- `duration_ms` (integer). Duration in milliseconds.
- `prompt` (string, at most 10000 characters). The request the user typed for AI to create or remake an artifact.
- `message` (string, at most 10000 characters). The text of a feature request or contact message.
- `heard_text` (string, at most 500 characters). What speech recognition heard.
- `error_message` (string, at most 1000 characters). A human-readable error message.
- `context_artifact_count` (integer). Number of the user's artifacts with AI permission on that the agent was given.
- `ai_can_read` (boolean). Whether AI may read the artifact when it creates or remakes another one. On a change, the new value.
- `restored` (boolean). Whether the client returned to the screen the user was on before.
- `error_code` (string). A short machine-readable error code.
- `command` (enum: `pause`, `resume`, `repeat`, `next`, `done`, `extra`, `exit`). A player command. done is the trigger that finishes a counted step. extra is one of the artifact's own voice commands.
- `input` (enum: `button`, `voice`). How the user gave a command.
- `origin` (enum: `manual`, `ai`). Whether the user wrote the change by hand or AI made it.
- `task_status` (enum: `succeeded`, `failed`). How a create or remake task ended.
- `finish_reason` (enum: `completed`, `exited`). Whether the coach session reached the end or the user left it.
- `issue` (enum: `microphone_denied`, `speech_recognition_unsupported`, `audio_autoplay_blocked`, `speech_audio_failed`). A problem that stops voice from working in the player. The buttons keep working.
- `theme_before` (string). A color theme's id, before the change.
- `theme_after` (string). A color theme's id, after the change.
- `voice_id_before` (string). A coach voice's id, before the change.
- `voice_id_after` (string). A coach voice's id, after the change.
- `step_count_before` (integer). Number of steps in the artifact, before the change.
- `step_count_after` (integer). Number of steps in the artifact, after the change.

## Events

### `app_opened`

The client started, or a web client's page loaded or was refreshed.

- Emitted by: `website`
- `user_id`: may be null
- State before: none
- State after:
  - `screen`: any screen
  - Required screen fields: none
- Data:
  - Required: `restored`
  - Optional: none

### `screen_viewed`

The user moved from one screen to another.

- Emitted by: `website`
- `user_id`: may be null
- State before:
  - `screen`: any screen
  - Required screen fields: none
- State after:
  - `screen`: any screen
  - Required screen fields: none
- Data:
  - Required: none
  - Optional: none

### `client_error`

The client hit an error it showed to the user or recovered from.

- Emitted by: `website`
- `user_id`: may be null
- State before:
  - `screen`: any screen
  - Required screen fields: none
- State after: none
- Data:
  - Required: `error_code`
  - Optional: `error_message`

### `user_registered`

A new user was created by typing a name. Also counts as a login.

- Emitted by: `server`
- `user_id`: required
- State before: none
- State after: none
- Data:
  - Required: none
  - Optional: none

### `user_logged_in`

An existing user logged in.

- Emitted by: `server`
- `user_id`: required
- State before: none
- State after: none
- Data:
  - Required: none
  - Optional: none

### `user_logged_out`

The user logged out.

- Emitted by: `server`
- `user_id`: required
- State before: none
- State after: none
- Data:
  - Required: none
  - Optional: none

### `settings_changed`

The user saved new settings. data holds the values before and after.

- Emitted by: `server`
- `user_id`: required
- State before: none
- State after: none
- Data:
  - Required: `theme_before`, `theme_after`, `voice_id_before`, `voice_id_after`
  - Optional: none

### `voice_previewed`

The user played a sample of a coach voice. state_before holds the voice in use, data the one previewed.

- Emitted by: `website`
- `user_id`: required
- State before:
  - `screen`: `settings`
  - Required screen fields: `voice_id`
- State after: none
- Data:
  - Required: `voice_id`
  - Optional: none

### `example_prompt_picked`

The user picked an example prompt, which opens the create box filled with it.

- Emitted by: `website`
- `user_id`: required
- State before:
  - `screen`: `artifact_list`
  - Required screen fields: none
- State after:
  - `screen`: `create`
  - Required screen fields: none
- Data:
  - Required: `example_prompt_id`
  - Optional: none

### `create_requested`

The user asked AI to create an artifact. The task starts.

- Emitted by: `server`
- `user_id`: required
- State before: none
- State after: none
- Data:
  - Required: `task_id`, `prompt`, `context_artifact_count`
  - Optional: none

### `create_finished`

A create task ended. On success, artifact_id is the new artifact.

- Emitted by: `server`
- `user_id`: required
- State before: none
- State after: none
- Data:
  - Required: `task_id`, `task_status`, `duration_ms`
  - Optional: `artifact_id`, `error_code`, `error_message`

### `remake_requested`

The user asked AI to remake an open artifact. The task starts.

- Emitted by: `server`
- `user_id`: required
- State before: none
- State after: none
- Data:
  - Required: `task_id`, `artifact_id`, `prompt`, `context_artifact_count`
  - Optional: none

### `remake_finished`

A remake task ended.

- Emitted by: `server`
- `user_id`: required
- State before: none
- State after: none
- Data:
  - Required: `task_id`, `artifact_id`, `task_status`, `duration_ms`
  - Optional: `error_code`, `error_message`

### `artifact_created`

An artifact was saved for the first time, by hand or by a create task.

- Emitted by: `server`
- `user_id`: required
- State before: none
- State after: none
- Data:
  - Required: `artifact_id`, `origin`, `step_count`
  - Optional: `task_id`

### `artifact_updated`

An artifact was changed, by a manual edit or by a remake task.

- Emitted by: `server`
- `user_id`: required
- State before: none
- State after: none
- Data:
  - Required: `artifact_id`, `origin`, `step_count_before`, `step_count_after`
  - Optional: `task_id`

### `artifact_deleted`

The user deleted an artifact.

- Emitted by: `server`
- `user_id`: required
- State before: none
- State after: none
- Data:
  - Required: `artifact_id`
  - Optional: none

### `artifact_ai_access_changed`

The user turned the AI permission of an artifact on or off. ai_can_read is the new value.

- Emitted by: `server`
- `user_id`: required
- State before: none
- State after: none
- Data:
  - Required: `artifact_id`, `ai_can_read`
  - Optional: none

### `player_started`

The user started the coach player on an artifact. state_before holds the playlist settings it starts with.

- Emitted by: `website`
- `user_id`: required
- State before:
  - `screen`: `artifact`
  - Required screen fields: `shuffle`, `random`, `repeat`
- State after:
  - `screen`: `player`
  - Required screen fields: none
- Data:
  - Required: `artifact_id`, `step_count`
  - Optional: none

### `player_command`

The player took a command, from a button or by voice. heard_text is what was heard for a voice command.

- Emitted by: `website`
- `user_id`: required
- State before:
  - `screen`: `player`
  - Required screen fields: `player_state`, `step_index`
- State after:
  - `screen`: `player`
  - Required screen fields: `player_state`, `step_index`
- Data:
  - Required: `artifact_id`, `command`, `input`
  - Optional: `heard_text`

### `voice_command_unmatched`

Speech recognition heard something in the player that matched no command.

- Emitted by: `website`
- `user_id`: required
- State before:
  - `screen`: `player`
  - Required screen fields: `player_state`, `step_index`
- State after: none
- Data:
  - Required: `artifact_id`, `heard_text`
  - Optional: none

### `player_issue`

Voice stopped working in the player: no microphone permission, no speech recognition, or no coach audio.

- Emitted by: `website`
- `user_id`: required
- State before:
  - `screen`: `player`
  - Required screen fields: none
- State after: none
- Data:
  - Required: `artifact_id`, `issue`
  - Optional: none

### `player_finished`

A coach session ended, at the last step or because the user left the player.

- Emitted by: `website`
- `user_id`: required
- State before:
  - `screen`: `player`
  - Required screen fields: `step_index`
- State after:
  - `screen`: any screen
  - Required screen fields: none
- Data:
  - Required: `artifact_id`, `finish_reason`, `duration_ms`, `steps_done`, `step_count`
  - Optional: none

### `session_logged`

A finished coach session was saved to the Session Log.

- Emitted by: `server`
- `user_id`: required
- State before: none
- State after: none
- Data:
  - Required: `session_log_id`, `artifact_id`, `duration_ms`, `steps_done`
  - Optional: none

### `session_log_deleted`

The user deleted a Session Log row.

- Emitted by: `server`
- `user_id`: required
- State before: none
- State after: none
- Data:
  - Required: `session_log_id`
  - Optional: none

### `feature_request_submitted`

The user sent a feature request.

- Emitted by: `server`
- `user_id`: required
- State before: none
- State after: none
- Data:
  - Required: `message`
  - Optional: none

### `contact_message_submitted`

The user sent a contact message. Also allowed before login.

- Emitted by: `server`
- `user_id`: may be null
- State before: none
- State after: none
- Data:
  - Required: `message`
  - Optional: none

<!-- END GENERATED -->
