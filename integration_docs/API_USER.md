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
  "api_version_status": "development",
  "accepted_api_versions": ["0.1.0"]
}
```

## POST /telemetry/events

Send a batch of telemetry events. Each event is checked against `configs/telemetry/`: matching events are stored, the rest are rejected with reasons. `200` when all were accepted, `422` when any was rejected, `413` with code `telemetry_too_many_events` when the batch is too big. The event format and the full list of events are in `TELEMETRY.md`.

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

A user is only a name, with no password: anyone can log in as any listed user. Registering or logging in opens a login session and answers with its `token`. Send it on calls that need a logged-in user:

```http
Authorization: Bearer kcIpxj-10KZ8vUvjRkP6Muw18MKCyIuVhFHEw-paHYk
```

A login session lasts until `POST /auth/logout`. Each register or login opens a new one, so one user can be logged in on several clients. Without a valid token those calls answer `401`, code `not_logged_in`.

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
  "token": "kcIpxj-10KZ8vUvjRkP6Muw18MKCyIuVhFHEw-paHYk",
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
  "token": "Zp1u0m3vXr6k2Qw8yT4nB7cD9fG5hJ0aLsE3iO6uY1M",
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

End the caller's login session. Its token stops working. Needs login. Answers `204` with no body.

```http
POST /auth/logout
Authorization: Bearer kcIpxj-10KZ8vUvjRkP6Muw18MKCyIuVhFHEw-paHYk
```

```http
HTTP/1.1 204 No Content
```

Emits `user_logged_out`.

### GET /users/me/settings

The logged-in user's settings. Needs login.

- `theme`: one of `black`, `blue`, `cyan`, `ocean`, `cyberpunk`. New users get `black`.
- `voice_id`: the coach voice, one of the ids in `configs/content/coach_voices.json`. New users get `Leda`.

```http
GET /users/me/settings
Authorization: Bearer kcIpxj-10KZ8vUvjRkP6Muw18MKCyIuVhFHEw-paHYk
```

```json
{"theme": "black", "voice_id": "Leda"}
```

### PATCH /users/me/settings

Change some settings and keep the others. Send only the ones to change. Answers with all settings after the change. Needs login.

```http
PATCH /users/me/settings
Authorization: Bearer kcIpxj-10KZ8vUvjRkP6Muw18MKCyIuVhFHEw-paHYk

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
