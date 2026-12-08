"""Errors answered with a code and message from a config.

Raise ApiError with one of the answers of a config. The app answers it as
{"error": {"code", "message", ...details}} with the answer's status.
"""

from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse

from app.core.config import ErrorAnswer


class ApiError(Exception):
    def __init__(self, answer: ErrorAnswer, **details: Any) -> None:
        super().__init__(answer.code)
        self.answer = answer
        self.details = details


def error_response(answer: ErrorAnswer, **details: Any) -> JSONResponse:
    return JSONResponse(
        status_code=answer.status,
        content={"error": {"code": answer.code, "message": answer.message, **details}},
    )


async def handle_api_error(request: Request, error: Exception) -> JSONResponse:
    assert isinstance(error, ApiError)
    return error_response(error.answer, **error.details)
