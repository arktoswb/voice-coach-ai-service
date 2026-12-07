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

Send a batch of telemetry events. Each event is checked against `configs/system/telemetry.json`: matching events are stored, the rest are rejected with reasons. `200` when all were accepted, `422` when any was rejected, `413` with code `telemetry_too_many_events` when the batch is too big. The event format and the full list of events are in `TELEMETRY.md`.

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
