"""Providers: one class per provider that answers a prompt with JSON text, or
draws an image or a video from a prompt and a reference image.

A provider only talks to its API. It does not parse the answer: the core
validates it against the agent's output schema, so a fake provider in tests goes
through the same checks. Placeholder providers in the routes config have no
class here, and a call routed to one fails as a provider failure.
"""

import base64
import binascii
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol

import openai
from openai.lib._pydantic import to_strict_json_schema
from pydantic import BaseModel

from app.core.config import AppConfig, ConfigError, ImageRoute, VideoRoute
from app.services.media.files import MediaFile


class ProviderError(Exception):
    """The provider could not answer. retryable: the same request may work if
    sent again, as after a timeout, a lost connection, a rate limit or a server
    error. The core does the retrying; providers send each request once."""

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


@dataclass(frozen=True)
class ProviderRequest:
    model: str
    timeout_seconds: float
    reasoning_effort: str | None
    max_output_tokens: int
    temperature: float | None
    system_prompt: str
    user_prompt: str
    output_schema: type[BaseModel]


@dataclass(frozen=True)
class ProviderAnswer:
    text: str
    tokens_input: int | None
    tokens_output: int | None


@dataclass(frozen=True)
class ImageRequest:
    # The model and its settings.
    route: ImageRoute
    timeout_seconds: float
    prompt: str
    reference: MediaFile


@dataclass(frozen=True)
class VideoRequest:
    route: VideoRoute
    timeout_seconds: float
    prompt: str
    # On the route's canvas.
    reference: MediaFile
    # Whether the reference is also the first and the last frame, so the video
    # loops. Otherwise it only shows the character, as when it has a pose of
    # its own.
    starts_as_reference: bool
    seconds: int


@dataclass(frozen=True)
class DrawnAnswer:
    # WebP for an image, a video file for a video.
    data: bytes
    tokens_input: int | None
    tokens_output: int | None


class Provider(Protocol):
    def complete(self, request: ProviderRequest) -> ProviderAnswer: ...

    def draw(self, request: ImageRequest) -> DrawnAnswer: ...

    def film(self, request: VideoRequest) -> DrawnAnswer: ...


Providers = Mapping[str, Provider]


class OpenAIProvider:
    """OpenAI Responses API with a strict JSON schema for the output, and the
    Images API's edit endpoint, which draws from a reference image."""

    def __init__(self, config: AppConfig, api_key_secret: str) -> None:
        self._config = config
        self._api_key_secret = api_key_secret
        self._client: openai.OpenAI | None = None
        self._key: str | None = None

    def _get_client(self) -> openai.OpenAI:
        # Made on first use, so the service starts without the key.
        if self._client is None:
            try:
                key = self._config.secrets.require(self._api_key_secret)
            except ConfigError as error:
                raise ProviderError(str(error)) from error
            # The core retries, so it can log each attempt and use the agent's
            # call settings.
            self._client = openai.OpenAI(api_key=key, max_retries=0)
            self._key = key
        return self._client

    def complete(self, request: ProviderRequest) -> ProviderAnswer:
        params: dict[str, Any] = {}
        if request.reasoning_effort is not None:
            params["reasoning"] = {"effort": request.reasoning_effort}
        if request.temperature is not None:
            params["temperature"] = request.temperature
        if request.system_prompt:
            params["instructions"] = request.system_prompt
        schema = request.output_schema
        try:
            response = self._get_client().responses.create(
                model=request.model,
                input=request.user_prompt,
                max_output_tokens=request.max_output_tokens,
                text={
                    "format": {
                        "type": "json_schema",
                        "name": schema.__name__,
                        "schema": to_strict_json_schema(schema),
                        "strict": True,
                    }
                },
                store=False,
                timeout=request.timeout_seconds,
                **params,
            )
        except openai.OpenAIError as error:
            raise ProviderError(
                describe_error(error, self._key), retryable=is_retryable(error)
            ) from error
        if response.status != "completed":
            details = response.incomplete_details or response.error
            raise ProviderError(f"Response {response.status}: {details}")
        usage = response.usage
        return ProviderAnswer(
            text=response.output_text,
            tokens_input=usage.input_tokens if usage else None,
            tokens_output=usage.output_tokens if usage else None,
        )

    def film(self, request: VideoRequest) -> DrawnAnswer:
        raise ProviderError("The OpenAI provider draws no videos")

    def draw(self, request: ImageRequest) -> DrawnAnswer:
        route = request.route
        params: dict[str, Any] = {
            "size": route.size,
            "quality": route.quality,
            "background": route.background,
            "output_format": "webp",
        }
        if route.output_compression is not None:
            params["output_compression"] = route.output_compression
        reference = request.reference
        extension = reference.content_type.removeprefix("image/")
        try:
            response = self._get_client().images.edit(
                model=route.model,
                image=(
                    f"reference.{extension}",
                    reference.data,
                    reference.content_type,
                ),
                prompt=request.prompt,
                timeout=request.timeout_seconds,
                **params,
            )
        except openai.OpenAIError as error:
            raise ProviderError(
                describe_error(error, self._key), retryable=is_retryable(error)
            ) from error
        encoded = response.data[0].b64_json if response.data else None
        if not encoded:
            raise ProviderError("The answer has no image")
        try:
            data = base64.b64decode(encoded, validate=True)
        except binascii.Error as error:
            raise ProviderError(f"The image is not base64: {error}") from error
        usage = response.usage
        return DrawnAnswer(
            data=data,
            tokens_input=usage.input_tokens if usage else None,
            tokens_output=usage.output_tokens if usage else None,
        )


# OpenAI API keys: sk- then letters, digits, - and _, or * where OpenAI's error
# messages mask the middle of a key.
_KEY_LIKE = re.compile(r"sk-[A-Za-z0-9_*-]+")
_REDACTED = "[redacted]"


def redact(text: str, key: str | None) -> str:
    """text without the key and without anything shaped like an OpenAI key."""
    if key:
        text = text.replace(key, _REDACTED)
    return _KEY_LIKE.sub(_REDACTED, text)


def describe_error(error: openai.OpenAIError, key: str | None) -> str:
    """An error message safe to log and store. OpenAI's messages for a bad key
    quote the key, whole or masked, so those keep only the error type, HTTP
    status and OpenAI's error code. Other messages are kept, redacted."""
    name = type(error).__name__
    if not isinstance(error, openai.APIStatusError):
        return f"{name}: {redact(str(error), key)}"
    summary = f"{name}: HTTP {error.status_code}"
    if error.code:
        summary += f", code {redact(error.code, key)}"
    if isinstance(error, openai.AuthenticationError | openai.PermissionDeniedError):
        return summary
    return f"{summary}: {redact(error.message, key)}"


# Statuses the OpenAI client itself retries: request timeout, lock conflict.
# Rate limits (429) and server errors (5xx) have their own error classes.
_RETRYABLE_STATUSES = {408, 409}


def is_retryable(error: openai.OpenAIError) -> bool:
    """Whether the same OpenAI request may work if sent again."""
    if isinstance(
        error,
        openai.APIConnectionError  # includes timeouts
        | openai.RateLimitError
        | openai.InternalServerError,
    ):
        return True
    return (
        isinstance(error, openai.APIStatusError)
        and error.status_code in _RETRYABLE_STATUSES
    )


def make_providers(config: AppConfig) -> dict[str, Provider]:
    """A provider for each implemented provider in the routes config."""
    # Here, as it imports this module.
    from app.services.agents.gemini import GeminiVideoProvider

    providers: dict[str, Provider] = {}
    for name, info in config.providers.routes.providers.items():
        if not info.implemented:
            continue
        if name == "openai" and info.api_key_secret is not None:
            providers[name] = OpenAIProvider(config, info.api_key_secret)
        elif name == "gemini_video":
            providers[name] = GeminiVideoProvider(config, info)
        else:
            raise ConfigError(f"Provider {name} is marked implemented but has no code")
    return providers
