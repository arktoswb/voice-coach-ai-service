"""Gemini API video generation, through its Interactions API."""

import base64
import binascii
from typing import Any

import httpx2

from app.core.config import AppConfig, ConfigError, ProviderInfo
from app.services.agents.providers import (
    DrawnAnswer,
    ImageRequest,
    ProviderAnswer,
    ProviderError,
    ProviderRequest,
    VideoRequest,
)
from app.services.media.files import MediaFile

# Kept out of the URL, so the key is never in a logged URL.
API_KEY_HEADER = "x-goog-api-key"
_RETRYABLE_STATUSES = {408, 409, 429}


def _picture(file: MediaFile) -> dict[str, Any]:
    data = base64.b64encode(file.data).decode()
    return {"type": "image", "data": data, "mime_type": file.content_type}


class GeminiVideoProvider:
    def __init__(
        self,
        config: AppConfig,
        info: ProviderInfo,
        transport: httpx2.BaseTransport | None = None,
    ) -> None:
        if info.url is None or info.api_key_secret is None:
            raise ConfigError("The Gemini video provider needs a url and a key secret")
        self._config = config
        self._url = info.url
        self._api_key_secret = info.api_key_secret
        self._client = httpx2.Client(transport=transport)

    def complete(self, request: ProviderRequest) -> ProviderAnswer:
        raise ProviderError("The Gemini video provider writes no text")

    def draw(self, request: ImageRequest) -> DrawnAnswer:
        raise ProviderError("The Gemini video provider draws no still images")

    def request_body(self, request: VideoRequest) -> dict[str, Any]:
        route = request.route
        picture = _picture(request.reference)
        body: dict[str, Any] = {
            "model": route.model,
            # Two pictures are the first and the last frame.
            "input": [
                *([picture, picture] if request.starts_as_reference else [picture]),
                {"type": "text", "text": request.prompt},
            ],
            "response_format": {
                "type": "video",
                "duration": f"{request.seconds}s",
                "resolution": route.resolution,
                "aspect_ratio": route.aspect_ratio,
            },
            # Google keeps stored requests for weeks.
            "store": False,
        }
        if not request.starts_as_reference:
            # One picture would be taken as the first frame.
            body["generation_config"] = {"video_config": {"task": "reference_to_video"}}
        return body

    def film(self, request: VideoRequest) -> DrawnAnswer:
        try:
            key = self._config.secrets.require(self._api_key_secret)
        except ConfigError as error:
            raise ProviderError(str(error)) from error
        try:
            response = self._client.post(
                self._url,
                json=self.request_body(request),
                headers={API_KEY_HEADER: key},
                timeout=request.timeout_seconds,
            )
        except httpx2.TransportError as error:
            raise ProviderError(
                f"{type(error).__name__}: {error}".replace(key, "[redacted]"),
                retryable=True,
            ) from error
        status = response.status_code
        if status != 200:
            # Google's body says why: a bad key, no credit, a refused prompt.
            raise ProviderError(
                f"HTTP {status}: {response.text[:1000]}".replace(key, "[redacted]"),
                retryable=status in _RETRYABLE_STATUSES or status >= 500,
            )
        try:
            return _read(response.json())
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            raise ProviderError(f"Unexpected answer: {error!r}") from error


def _read(answer: dict[str, Any]) -> DrawnAnswer:
    usage = answer.get("usage") or {}
    for step in answer.get("steps") or []:
        if step.get("type") != "model_output":
            continue
        for part in step.get("content") or []:
            if part.get("type") == "video" and part.get("data"):
                try:
                    data = base64.b64decode(part["data"], validate=True)
                except binascii.Error as error:
                    raise ProviderError(f"The video is not base64: {error}") from error
                return DrawnAnswer(
                    data=data,
                    tokens_input=usage.get("total_input_tokens"),
                    tokens_output=usage.get("total_output_tokens"),
                )
    raise ProviderError(f"The answer has no video, status {answer.get('status')}")
