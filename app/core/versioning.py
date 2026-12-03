"""API version check: answers each client by the rules in the versions config."""

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp

from app.core.config import (
    VersionAnswer,
    VersionCheckConfig,
    VersionsConfig,
    VersionStatus,
    parse_version,
)


def check_client_version(
    client_version: str | None, versions: VersionsConfig, check: VersionCheckConfig
) -> VersionAnswer | None:
    """None when the client is accepted, otherwise the answer to send."""
    answers = check.answers
    if not client_version:
        return answers.missing
    if parse_version(client_version) is None:
        return answers.invalid
    entry = versions.find(client_version)
    if entry is None:
        return answers.unknown
    if entry.status is VersionStatus.RETIRED:
        return answers.retired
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
        exempt = (
            request.method == "OPTIONS" or request.url.path in self.check.exempt_paths
        )
        client_version = request.headers.get(self.check.client_version_header)
        answer = (
            None
            if exempt
            else check_client_version(client_version, self.versions, self.check)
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
                        "client_version": client_version,
                        "accepted_versions": self.versions.accepted,
                    }
                },
            )
        response.headers[self.check.api_version_header] = self.versions.current.version
        return response
