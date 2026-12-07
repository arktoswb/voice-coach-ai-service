# API for clients

Base URL when run locally: `http://127.0.0.1:8000`.

## Versions

Clients and the service have separate version lines. Every call sends two headers:

- `X-API-Version`: the API version the client was built against, as `MAJOR.MINOR.PATCH`. This is a version of this service, from `configs/versions.json`, not the client's own version. The service checks it.
- `X-Client-Version`: the client's own version, in any format. Recorded for telemetry, never checked.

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
