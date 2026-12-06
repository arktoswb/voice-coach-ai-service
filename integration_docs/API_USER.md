# API for clients

Base URL when run locally: `http://127.0.0.1:8000`.

## Client version

Every call sends the client's version in the `X-Client-Version` header, as `MAJOR.MINOR.PATCH`. Every response carries the service's own version in `X-API-Version`.

The service answers by the rules in `configs/versions.json`:

- Any version listed in `versions.json`, released or in development: the call goes through.
- Header missing: `400`, code `client_version_missing`.
- Not `MAJOR.MINOR.PATCH`: `400`, code `client_version_invalid`.
- Not listed in `versions.json`: `400`, code `client_version_unknown`.

`GET /health`, `/docs`, `/redoc`, `/openapi.json` and CORS preflight requests need no version.

Error example:

```http
GET /some-endpoint
X-Client-Version: 0.0.9
```

```http
HTTP/1.1 400 Bad Request
X-API-Version: 0.1.0

{
  "error": {
    "code": "client_version_unknown",
    "message": "This service does not know the client version.",
    "client_version": "0.0.9",
    "accepted_versions": ["0.1.0"]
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
  "accepted_client_versions": ["0.1.0"]
}
```
