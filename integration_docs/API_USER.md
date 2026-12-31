# API for clients

Base URL when run locally: `http://127.0.0.1:8000`.

## Versions

Clients and the service have separate version lines. Every call sends two headers:

- `X-API-Version`: the API version the client was built against, as `MAJOR.MINOR.PATCH`. This is a version of this service, from `configs/versions.json`, not the client's own version. The service checks it.
- `X-Client-Version`: the client's own version, in any format. Recorded for telemetry, never checked.

Every call also sends the telemetry headers `X-Client-System` (a JSON object), `X-Session-Id` and `X-Client-Time`. They are not checked, and events the service emits for the call take their envelope from them. See `TELEMETRY.md`.

Every response carries `X-Service-API-Version`: the service's current API version.

The service answers by the rules in `configs/versions.json`:

- Any API version listed there, released or in development: the call goes through.
- `X-API-Version` missing: `400`, code `api_version_missing`.
- Not `MAJOR.MINOR.PATCH`: `400`, code `api_version_invalid`.
- Not listed: `400`, code `api_version_unknown`.

`GET /health`, `/docs`, `/redoc`, `/openapi.json` and CORS preflight requests need no version.

Error example:

```http
GET /some-endpoint
X-API-Version: 0.0.9
X-Client-Version: 1.2.0
```

```http
HTTP/1.1 400 Bad Request
X-Service-API-Version: 0.1.0

{
  "error": {
    "code": "api_version_unknown",
    "message": "This service does not know the requested API version.",
    "requested_api_version": "0.0.9",
    "accepted_api_versions": ["0.1.0"]
  }
}
```

## GET /health

No version header needed.

```http
GET /health
```

```json
{
  "status": "ok",
  "service": "voice-coach-ai-service",
  "api_version": "0.1.0",
  "api_version_status": "released",
  "accepted_api_versions": ["0.1.0"]
}
```

## POST /telemetry/events

Send a batch of telemetry events. Each event is checked against `configs/telemetry/`: matching events are stored, the rest are rejected with reasons. `200` when all were accepted, `422` when any was rejected, `413` with code `telemetry_too_many_events` when the batch is too big. A batch can be resent after a failed request: an event sent again with the same `event_id` is stored once. The event format and the full list of events are in `TELEMETRY.md`.

```http
POST /telemetry/events
X-API-Version: 0.1.0
X-Client-Version: 0.1.0

{
  "events": [
    {
      "event_id": "0b6f1c1e-6a3e-4f5e-9d7c-2f7f6a2a4b10",
      "event": "screen_viewed",
      "client_system": {"client": "website", "device_type": "desktop", "browser": "chrome"},
      "time_user": "2026-12-07T10:15:02.300+01:00",
      "session_id": "s_8d2f",
      "user_id": "u_42",
      "state_before": {"screen": "artifact_list"},
      "state_after": {"screen": "artifact", "artifact_id": "a_7"}
    }
  ]
}
```

```json
{
  "accepted": ["0b6f1c1e-6a3e-4f5e-9d7c-2f7f6a2a4b10"],
  "rejected": []
}
```

## Errors

Error answers, including the version check above, share one shape. `code` is stable; `message` is for people; some errors add fields. The one exception: a request body that does not match the endpoint's fields, such as a missing field or a field of the wrong type, answers `422` with FastAPI's `detail` list.

```json
{
  "error": {
    "code": "user_name_taken",
    "message": "A user with this name already exists. Log in as that user or pick another name."
  }
}
```

## Users and login

A user is only a name, with no password: anyone can log in as any listed user. Registering or logging in answers with a `token`. Send it on calls that need a logged-in user:

```http
Authorization: Bearer 1
```

Treat the token as an opaque string: store it at login, send it, forget it at logout. Do not build it or read anything from it. The service keeps no login state, so a token does not expire and keeps working after logout, until the user is deleted; a later version may issue signed tokens that expire. Without a valid token those calls answer `401`, code `not_logged_in`.

The examples below leave out the version and telemetry headers that every call sends.

### GET /users

Every user, oldest first, to pick one to log in as. No login needed.

```http
GET /users
```

```json
{
  "users": [
    {"id": 1, "name": "Anna", "created_at": "2026-12-07T09:15:02.481000Z"},
    {"id": 2, "name": "Ben", "created_at": "2026-12-07T09:20:41.112000Z"}
  ]
}
```

### POST /users

Register: create a user by typing a name, and log them in. Spaces at both ends of the name are dropped. Names are unique, ignoring case. A new user gets the default settings. Answers `201`.

```http
POST /users

{"name": "Anna"}
```

```json
{
  "token": "1",
  "user": {
    "id": 1,
    "name": "Anna",
    "created_at": "2026-12-07T09:15:02.481000Z",
    "settings": {"theme": "black", "voice_id": "Leda"}
  }
}
```

Errors:

- `422`, code `user_name_invalid`: the name is empty or too long. Adds `min_length` and `max_length`.
- `409`, code `user_name_taken`: a user with this name exists.

Emits `user_registered`.

### POST /auth/login

Log in as an existing user, by id from `GET /users`. Answers like `POST /users`, with `200`.

```http
POST /auth/login

{"user_id": 1}
```

```json
{
  "token": "1",
  "user": {
    "id": 1,
    "name": "Anna",
    "created_at": "2026-12-07T09:15:02.481000Z",
    "settings": {"theme": "ocean", "voice_id": "Kore"}
  }
}
```

Errors: `404`, code `user_not_found`.

Emits `user_logged_in`.

### POST /auth/logout

Log out: the service records it, and the client forgets the token. Needs login. Answers `204` with no body.

```http
POST /auth/logout
Authorization: Bearer 1
```

```http
HTTP/1.1 204 No Content
```

Emits `user_logged_out`.

### DELETE /users/me

Delete the logged-in user, with all their artifacts and Session Log entries. This cannot be undone, so ask the user to confirm first. Needs login. Answers `204` with no body.

```http
DELETE /users/me
Authorization: Bearer 1
```

```http
HTTP/1.1 204 No Content
```

- The token stops working: calls with it answer `401`, code `not_logged_in`, a second delete included. Forget it, as at logout.
- The name is free to register again. The new user gets a new id and none of the old data.
- Feature requests, contact messages and the log of agent calls stay, no longer linked to the user. Their text is kept as it was.
- An artifact task still running saves nothing, and can no longer be polled.

Emits `user_deleted`.

### GET /users/me/settings

The logged-in user's settings. Needs login.

- `theme`: one of `black`, `blue`, `cyan`, `ocean`, `cyberpunk`. New users get `black`.
- `voice_id`: the coach voice, one of the ids from `GET /content/voices`. New users get the default there, `Leda`. Send it with `POST /speech`.

```http
GET /users/me/settings
Authorization: Bearer 1
```

```json
{"theme": "black", "voice_id": "Leda"}
```

### PATCH /users/me/settings

Change some settings and keep the others. Send only the ones to change. Answers with all settings after the change. Needs login.

```http
PATCH /users/me/settings
Authorization: Bearer 1

{"theme": "ocean"}
```

```json
{"theme": "ocean", "voice_id": "Leda"}
```

Errors:

- `422`, code `theme_unknown` or `voice_unknown`. Adds `accepted`, the allowed values.

```json
{
  "error": {
    "code": "theme_unknown",
    "message": "Unknown theme.",
    "accepted": ["black", "blue", "cyan", "ocean", "cyberpunk"]
  }
}
```

Emits `settings_changed` when a value changed.

## Content

### GET /content/example-prompts

Example prompts for the create box, one per use case, from `configs/content/example_prompts.json`. Show them, for example, on an empty artifact list; a picked one fills the create box. `id` is stable, for telemetry. No login needed.

```http
GET /content/example-prompts
```

```json
{
  "prompts": [
    {
      "id": "twister",
      "title": "Twister",
      "prompt": "Call out Twister moves that every player does: every hand and foot on every color, picked at random. Mix in fun extra moves, such as head on a color or take a shot. Keep going until we say stop."
    },
    {
      "id": "yoga_flow",
      "title": "Yoga flow",
      "prompt": "A gentle 10 minute morning yoga flow for a beginner, about one minute per pose, ending with a short rest."
    }
  ]
}
```

### GET /content/voices

The coach voices a user can pick, from `configs/content/coach_voices.json`, and the default, which a new user gets. Show `name` in the voice picker; the service gives the id when the voice has no name of its own. Save `id` with `PATCH /users/me/settings` and send it with `POST /speech`. A voice can be previewed by speaking a sample text with `POST /speech`. No login needed.

```http
GET /content/voices
```

```json
{
  "default": "Leda",
  "voices": [
    {"id": "Leda", "name": "Leda"},
    {"id": "Puck", "name": "Puck"}
  ]
}
```

## Artifacts

A user's coach artifacts. Each is one document, in the format of `COACH_ARTIFACT_SCHEMA.md`. A new user has none. Every call needs login, and sees only the logged-in user's artifacts: another user's artifact answers `404`, code `artifact_not_found`, like one that does not exist.

An artifact in an answer:

- `id`: the artifact's id.
- `created_at`, `updated_at`: UTC times. `updated_at` changes when the document does.
- `document`: the document.
- `can_undo`: whether `POST /artifacts/{id}/undo` would undo a change now.

Create and update take the artifact's content and repair it, so it always plays. They answer with the saved artifact and `repairs`, the list of what was changed or dropped, for people; empty when nothing was. The content and the repairs are described in `COACH_ARTIFACT_SCHEMA.md`.

### GET /artifacts

The user's artifacts, newest first.

```http
GET /artifacts
Authorization: Bearer 1
```

```json
{
  "artifacts": [
    {
      "id": 7,
      "created_at": "2026-12-08T09:15:02.481000Z",
      "updated_at": "2026-12-08T09:15:02.481000Z",
      "document": {
        "schema_version": 1,
        "title": "Morning yoga",
        "description": "A short flow",
        "step_kind": "timed",
        "steps": [
          {"text": "Mountain pose", "seconds": 60},
          {"text": "Downward dog", "seconds": 45}
        ],
        "playlist": {"shuffle": false, "random": false, "repeat": false},
        "remake_placeholders": [],
        "ai_can_read": true
      },
      "can_undo": false
    }
  ]
}
```

### GET /artifacts/{id}

One artifact, as in the list.

```http
GET /artifacts/7
Authorization: Bearer 1
```

Errors: `404`, code `artifact_not_found`.

### POST /artifacts

Create an artifact by hand. `ai_can_read` starts `true`. Answers `201`.

```http
POST /artifacts
Authorization: Bearer 1

{
  "title": "Morning yoga",
  "description": "A short flow",
  "steps": ["Mountain pose. 1 minute", {"text": "Downward dog"}, "45 seconds"]
}
```

```json
{
  "artifact": {
    "id": 7,
    "created_at": "2026-12-08T09:15:02.481000Z",
    "updated_at": "2026-12-08T09:15:02.481000Z",
    "document": {
      "schema_version": 1,
      "title": "Morning yoga",
      "description": "A short flow",
      "step_kind": "timed",
      "steps": [
        {"text": "Mountain pose", "seconds": 60},
        {"text": "Downward dog", "seconds": 45}
      ],
      "playlist": {"shuffle": false, "random": false, "repeat": false},
      "remake_placeholders": [],
      "ai_can_read": true
    },
    "can_undo": false
  },
  "repairs": [
    "step 3: '45 seconds' has no text; dropped",
    "step 'Downward dog' had no seconds; 45 given"
  ]
}
```

Errors:

- `422`, code `artifact_title_invalid`: the title is empty.
- `422`, code `artifact_no_steps`: no step is usable. Adds `repairs`.
- `422` with FastAPI's `detail` list: a field of the wrong type, or a field the content does not have, including `schema_version` and `ai_can_read`.

Emits `artifact_created`.

### PUT /artifacts/{id}

Replace the artifact's content: send all of it, as for create. Keeps `ai_can_read`. A change can be undone with `POST /artifacts/{id}/undo`. Answers like create, with `200`.

```http
PUT /artifacts/7
Authorization: Bearer 1

{
  "title": "Evening yoga",
  "steps": ["Child's pose. 2 minutes"],
  "playlist": {"repeat": true}
}
```

Errors: as for create, and:

- `404`, code `artifact_not_found`.
- `409`, code `artifact_write_conflict`: the artifact changed twice while this request was saved. Load it again and retry. A change saved at the same moment as another, such as an edit and an AI permission change from two tabs, never undoes the other: the service retries once against the newer document first.

Emits `artifact_updated` when the document changed.

### DELETE /artifacts/{id}

Delete the artifact. Answers `204` with no body.

```http
DELETE /artifacts/7
Authorization: Bearer 1
```

Errors: `404`, code `artifact_not_found`.

Emits `artifact_deleted`.

### PUT /artifacts/{id}/ai-access

Allow or forbid agents that create or remake another artifact to read this one. Answers with the artifact, as `GET /artifacts/{id}` does.

```http
PUT /artifacts/7/ai-access
Authorization: Bearer 1

{"ai_can_read": false}
```

Errors: `404`, code `artifact_not_found`; `409`, code `artifact_write_conflict`, as for `PUT /artifacts/{id}`.

Emits `artifact_ai_access_changed` when the value changed.

## Creating and remaking artifacts with AI

The user types what they want, and an agent writes the artifact. This runs as a task: the start call answers `202` at once with a pending task, and the client polls it until it ends. There is no streaming. Every call needs login, and a user sees only their own tasks.

- Poll as the task's `client_polling` says: every `interval_seconds`, and stop waiting `give_up_after_seconds` after starting the task. The task goes on when the client stops waiting, and its result is saved, so the artifact list shows it later.
- The agent reads the user's newest artifacts with `ai_can_read` on, at most 50 of them, to fit what the user already has. It never reads artifacts with `ai_can_read` off, nor another user's. The artifact being remade is read whatever its `ai_can_read`, and does not count toward the 50.
- Each service process runs at most 4 tasks at once, for all users together. More tasks stay `pending` until a slot frees, in the order they came.
- The agent writes the whole document, including `remake_placeholders`: example requests for the remake box, only for changes a remake can make within the limits in `COACH_ARTIFACT_SCHEMA.md`. Show them as placeholder text, and a picked one can be sent as the next remake's `prompt`.
- The agent's answer is repaired like content a client sends, and the task lists the repairs.
- Tasks live in the service's memory. After a restart, polling an old task answers `404`, code `artifact_task_not_found`: nothing was saved by it unless the artifact list shows it. A finished task can be polled for an hour.

A task in an answer:

- `task_id`: the id to poll.
- `kind`: `create` or `remake`.
- `status`: `pending`, `succeeded` or `failed`.
- `prompt`: the request, spaces at both ends dropped.
- `artifact_id`: the artifact to remake. Null for a create.
- `saved_as`: once `succeeded`, how the artifact was saved. `new` for a create, and for a remake whose request no longer fit the artifact: a new artifact was saved and the remade one kept unchanged. `replaced` for a remake that changed the artifact itself. Null otherwise.
- `saved_artifact_id`: once `succeeded`, the artifact saved: the new one, or the one replaced. Null otherwise.
- `artifact`: once `succeeded`, the saved artifact as stored now, as `GET /artifacts/{id}` answers it. Null before, on failure, and if the artifact was deleted since. Open this one after a remake: it may not be the one remade.
- `repairs`: what the repair changed or dropped in the agent's answer. Also set on a failure with code `artifact_no_steps`.
- `client_polling`: while `pending`, how to poll the task: `{"interval_seconds", "give_up_after_seconds"}`. Null once the task ended. Use the values of each answer, since the service can change them.
- `error`: once `failed`, `{"code", "message"}`. Null otherwise. Codes:
  - `artifact_task_agent_failed`: the agent call failed. Try again.
  - `artifact_no_steps`, `artifact_title_invalid`: the agent's answer had nothing playable. Try again, perhaps with other words.
  - `artifact_changed_while_remaking`: the artifact's content was edited while the agent remade it, so the remake was not saved and the edit stays. A change of `ai_can_read` alone does not count. A remake saved as new is not refused for this.
  - `artifact_not_found`: the artifact was deleted while the agent remade it, and the remake would have replaced it.
  - `artifact_task_crashed`: a bug in the service. Try again.

The current version of a remade artifact stays until the remake is saved, so a failed task changes nothing. A saved remake can be undone with `POST /artifacts/{id}/undo`.

### POST /artifact-tasks/create

Start creating an artifact from the user's request. Answers `202` with the task.

```http
POST /artifact-tasks/create
Authorization: Bearer 1

{"prompt": "10 minute morning yoga flow for a beginner, 1 minute each pose."}
```

```json
{
  "task_id": "t_3f9c2a7e5b1d4c6e8a0f2b4d6c8e0a1b",
  "kind": "create",
  "status": "pending",
  "prompt": "10 minute morning yoga flow for a beginner, 1 minute each pose.",
  "artifact_id": null,
  "saved_as": null,
  "saved_artifact_id": null,
  "artifact": null,
  "repairs": [],
  "error": null,
  "client_polling": {"interval_seconds": 2, "give_up_after_seconds": 300}
}
```

Errors:

- `422`, code `artifact_task_prompt_invalid`: the prompt is empty or longer than 2000 characters. Adds `max_length`.

Emits `create_requested`. When the task ends, emits `artifact_created` with origin `ai` if it saved one, then `create_finished`.

### POST /artifact-tasks/remake

Start remaking an artifact as the user asks. Answers `202` with the task. The agent either changes the artifact, which keeps its id and `ai_can_read`, or, when the request no longer fits the artifact's purpose (trigonometry questions asked of a yoga flow), saves a new artifact with `ai_can_read` on and keeps the remade one unchanged. The task's `saved_as` says which. While a remake of the same artifact runs, answers that task instead of starting another.

```http
POST /artifact-tasks/remake
Authorization: Bearer 1

{"artifact_id": 7, "prompt": "Make every pose 30 seconds longer"}
```

```json
{
  "task_id": "t_8b1e4d2c6a9f4e7b8c3d5a1f0e2b4c6d",
  "kind": "remake",
  "status": "pending",
  "prompt": "Make every pose 30 seconds longer",
  "artifact_id": 7,
  "saved_as": null,
  "saved_artifact_id": null,
  "artifact": null,
  "repairs": [],
  "error": null,
  "client_polling": {"interval_seconds": 2, "give_up_after_seconds": 300}
}
```

Errors:

- `422`, code `artifact_task_prompt_invalid`, as for create.
- `404`, code `artifact_not_found`.

Emits `remake_requested` when a task starts. When it ends, emits `artifact_updated` with origin `ai` if it replaced the document, or `artifact_created` with origin `ai` if it saved a new artifact, then `remake_finished`.

### GET /artifact-tasks/{task_id}

The task, to poll until `status` is no longer `pending`.

```http
GET /artifact-tasks/t_8b1e4d2c6a9f4e7b8c3d5a1f0e2b4c6d
Authorization: Bearer 1
```

```json
{
  "task_id": "t_8b1e4d2c6a9f4e7b8c3d5a1f0e2b4c6d",
  "kind": "remake",
  "status": "succeeded",
  "prompt": "Make every pose 30 seconds longer",
  "artifact_id": 7,
  "saved_as": "replaced",
  "saved_artifact_id": 7,
  "artifact": {
    "id": 7,
    "created_at": "2026-12-08T09:15:02.481000Z",
    "updated_at": "2026-12-08T09:16:40.112000Z",
    "document": {
      "schema_version": 1,
      "title": "Morning yoga",
      "description": "A short flow",
      "step_kind": "timed",
      "steps": [
        {"text": "Mountain pose", "seconds": 90},
        {"text": "Downward dog", "seconds": 75}
      ],
      "playlist": {"shuffle": false, "random": false, "repeat": false},
      "remake_placeholders": [
        "Add a short breathing exercise at the end",
        "Play the poses in a random order",
        "Add a switch sides command"
      ],
      "ai_can_read": true
    },
    "can_undo": true
  },
  "repairs": [],
  "error": null,
  "client_polling": null
}
```

A failed task:

```json
{
  "task_id": "t_8b1e4d2c6a9f4e7b8c3d5a1f0e2b4c6d",
  "kind": "remake",
  "status": "failed",
  "prompt": "Make every pose 30 seconds longer",
  "artifact_id": 7,
  "saved_as": null,
  "saved_artifact_id": null,
  "artifact": null,
  "repairs": [],
  "error": {
    "code": "artifact_changed_while_remaking",
    "message": "The artifact was edited while AI remade it, so the remake was not saved. Try again."
  }
}
```

Errors: `404`, code `artifact_task_not_found`: no such task for this user, or it was forgotten after a restart or an hour after it ended.

### POST /artifacts/{id}/undo

Undo the artifact's newest content change, whether the user made it by hand with `PUT /artifacts/{id}` or AI made it with a remake. The document before the change is put back, and `ai_can_read` stays as it is now. Calling it again undoes the change before that, up to the 20 newest changes of each artifact. A save that changes nothing is not a change. A change of `ai_can_read` is not undone, and creating an artifact is undone by deleting it.

A remake that saved a new artifact is undone on the new artifact: the artifact is deleted. Changes made to it since are undone first.

Answers with who made the change undone, `undone_origin`: `manual` or `ai`. And the artifact, or null when it was deleted. `can_undo` on the artifact says whether undo would work now.

```http
POST /artifacts/7/undo
Authorization: Bearer 1
```

```json
{
  "undone_origin": "ai",
  "artifact": {
    "id": 7,
    "created_at": "2026-12-08T09:15:02.481000Z",
    "updated_at": "2026-12-08T09:17:05.300000Z",
    "document": {
      "schema_version": 1,
      "title": "Morning yoga",
      "description": "A short flow",
      "step_kind": "timed",
      "steps": [
        {"text": "Mountain pose", "seconds": 60},
        {"text": "Downward dog", "seconds": 45}
      ],
      "playlist": {"shuffle": false, "random": false, "repeat": false},
      "remake_placeholders": [
        "Make every pose 30 seconds longer",
        "Add a short breathing exercise at the end"
      ],
      "ai_can_read": true
    },
    "can_undo": false
  }
}
```

Undoing a remake saved as new:

```json
{"undone_origin": "ai", "artifact": null}
```

Errors:

- `404`, code `artifact_not_found`.
- `404`, code `artifact_nothing_to_undo`: the artifact has no change left to undo.
- `409`, code `artifact_write_conflict`, as for `PUT /artifacts/{id}`.

Emits `change_undone`, then `artifact_updated` with origin `undo`, or `artifact_deleted`.

## Session Log

The user's log of coach sessions, as entries of free text. An entry can say anything: the client can write one when the player ends, and the user can write and edit entries by hand. Every call needs login, and sees only the logged-in user's entries.

An entry:

- `id`: the entry's id.
- `text`: any text, with line breaks kept. Spaces at both ends are dropped. At most 10000 characters.
- `created_at`: when the entry was added, a UTC time.
- `updated_at`: when the text last changed. Equal to `created_at` until the first edit.

### GET /session-log

The user's entries, newest first by when they were added. An edit does not move an entry.

```http
GET /session-log
Authorization: Bearer 1
```

```json
{
  "entries": [
    {
      "id": 4,
      "text": "Morning yoga, 10 minutes. Downward dog felt easier.",
      "created_at": "2026-12-09T06:10:00.481000Z",
      "updated_at": "2026-12-09T06:10:00.481000Z"
    }
  ]
}
```

### POST /session-log

Add an entry. Answers `201` with the entry.

```http
POST /session-log
Authorization: Bearer 1

{"text": "Morning yoga, 10 minutes. Downward dog felt easier."}
```

```json
{
  "id": 4,
  "text": "Morning yoga, 10 minutes. Downward dog felt easier.",
  "created_at": "2026-12-09T06:10:00.481000Z",
  "updated_at": "2026-12-09T06:10:00.481000Z"
}
```

Errors: `422`, code `session_log_text_invalid`: the text is empty or too long. Adds `max_length`.

Emits `session_logged`.

### PUT /session-log/{id}

Replace an entry's text. Answers `200` with the entry. The same text changes nothing.

```http
PUT /session-log/4
Authorization: Bearer 1

{"text": "Morning yoga, 15 minutes."}
```

```json
{
  "id": 4,
  "text": "Morning yoga, 15 minutes.",
  "created_at": "2026-12-09T06:10:00.481000Z",
  "updated_at": "2026-12-09T08:30:12.052000Z"
}
```

Errors:

- `404`, code `session_log_not_found`.
- `422`, code `session_log_text_invalid`, as for `POST /session-log`.

Emits `session_log_updated` when the text changed.

### DELETE /session-log/{id}

Delete an entry. Answers `204` with no body.

```http
DELETE /session-log/4
Authorization: Bearer 1
```

Errors: `404`, code `session_log_not_found`.

Emits `session_log_deleted`.

## Text to speech

### POST /speech

The text spoken in a coach voice, as audio: `200` with an MP3 body, `Content-Type: audio/mpeg`. Spaces at both ends of the text are dropped, and the text can be at most 1000 characters. Needs login.

The service calls Google Cloud Text-to-Speech with its own key, and keeps the audio, so the same text in the same voice is answered from the cache with no provider call. Asking for each step text as it plays is cheap the second time.

```http
POST /speech
Authorization: Bearer 1

{"text": "Mountain pose. 1 minute.", "voice_id": "Leda"}
```

```http
HTTP/1.1 200 OK
Content-Type: audio/mpeg

<MP3 bytes>
```

Errors:

- `422`, code `speech_text_invalid`: the text is empty or too long. Adds `max_length`.
- `422`, code `voice_unknown`: not an id from `GET /content/voices`. Adds `accepted`.
- `503`, code `speech_unavailable`: the service has no text to speech key. Asking again will not help.
- `502`, code `speech_provider_failed`: the provider did not answer. Try again.

Emits `speech_served` when it answers with audio.

## Feature requests and contact messages

Spaces at both ends of each text are dropped. Both answer `201` with the saved message's `id` and `created_at`.

Errors for both:

- `422`, code `feedback_message_invalid`: the message is empty or over 5000 characters. Adds `max_length`.
- `422`, code `feedback_field_too_long`: `name` is over 100 or `email` over 200 characters. Adds `field` and `max_length`.

### POST /feature-requests

Send a feature request. Needs login.

```http
POST /feature-requests
Authorization: Bearer 1

{"message": "A timer that counts down out loud."}
```

```json
{"id": 3, "created_at": "2026-12-09T10:15:02.481000Z"}
```

Emits `feature_request_submitted`.

### POST /contact-messages

Send a contact message, logged in or not. `name` and `email`, for an answer, are optional. When a token is sent, the message is saved with the user; a token that names no user answers `401`, code `not_logged_in`.

```http
POST /contact-messages

{"name": "Anna", "email": "anna@example.com", "message": "Can I use it offline?"}
```

```json
{"id": 5, "created_at": "2026-12-09T10:16:40.112000Z"}
```

Emits `contact_message_submitted`, with no user before login.
