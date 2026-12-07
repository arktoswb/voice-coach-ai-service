"""API version check: answers each request by the rules in the versions config.

Clients and the service have separate version lines. A client sends the API
version it was built against, which is checked, and its own version, which is
only recorded. Both are kept on request.state for later use (telemetry).
"""

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp

from app.core.config import (
    VersionAnswer,
    VersionCheckConfig,
    VersionsConfig,
    parse_version,
)


def check_api_version(
    requested_version: str | None, versions: VersionsConfig, check: VersionCheckConfig
) -> VersionAnswer | None:
    """None when the service serves the requested API version, else the answer."""
    answers = check.answers
    if not requested_version:
        return answers.missing
    if parse_version(requested_version) is None:
        return answers.invalid
    if versions.find(requested_version) is None:
        return answers.unknown
    return None


class VersionCheckMiddleware(BaseHTTPMiddleware):
    def __init__(
        self, app: ASGIApp, versions: VersionsConfig, check: VersionCheckConfig
    ) -> None:
        super().__init__(app)
        self.versions = versions
        self.check = check

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        response: Response
        requested_version = request.headers.get(self.check.requested_api_version_header)
        request.state.api_version = requested_version
        request.state.client_version = request.headers.get(
            self.check.client_version_header
        )
        exempt = (
            request.method == "OPTIONS" or request.url.path in self.check.exempt_paths
        )
        answer = (
            None
            if exempt
            else check_api_version(requested_version, self.versions, self.check)
        )
        if answer is None:
            response = await call_next(request)
        else:
            response = JSONResponse(
                status_code=answer.status,
                content={
                    "error": {
                        "code": answer.code,
                        "message": answer.message,
                        "requested_api_version": requested_version,
                        "accepted_api_versions": self.versions.accepted,
                    }
                },
            )
        response.headers[self.check.service_api_version_header] = (
            self.versions.current.version
        )
        return response
