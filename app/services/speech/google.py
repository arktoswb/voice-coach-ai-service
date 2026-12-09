"""Google Cloud Text-to-Speech, called with the service's API key.

Only talks to the API: the speech service checks the text and voice, and keeps
the cache. Each call is made once; the client asks again after a failure.
"""

import base64
from typing import Any, Protocol

import httpx2

from app.core.config import AppConfig, ConfigError

# The header Google reads the API key from. Kept out of the URL, so the key is
# never in a logged URL.
API_KEY_HEADER = "X-Goog-Api-Key"


class SpeechProviderError(Exception):
    """The provider gave no audio. unavailable: it is not set up, as when the
    key is missing, so asking again will not help."""

    def __init__(self, message: str, *, unavailable: bool = False) -> None:
        super().__init__(message)
        self.unavailable = unavailable


class Synthesizer(Protocol):
    def synthesize(self, text: str, voice_name: str) -> bytes: ...

    def close(self) -> None: ...


class GoogleSpeech:
    def __init__(
        self, config: AppConfig, transport: httpx2.BaseTransport | None = None
    ) -> None:
        self._config = config
        provider = config.speech.provider
        self._client = httpx2.Client(
            transport=transport, timeout=provider.timeout_seconds
        )

    def request_body(self, text: str, voice_name: str) -> dict[str, Any]:
        provider = self._config.speech.provider
        audio: dict[str, Any] = {"audioEncoding": provider.audio_encoding}
        if provider.speaking_rate is not None:
            audio["speakingRate"] = provider.speaking_rate
        return {
            "input": {"text": text},
            # The name alone picks the voice: a gender sent with it must agree,
            # or Google refuses the call.
            "voice": {"languageCode": provider.language_code, "name": voice_name},
            "audioConfig": audio,
        }

    def synthesize(self, text: str, voice_name: str) -> bytes:
        provider = self._config.speech.provider
        try:
            key = self._config.secrets.require(provider.api_key_secret)
        except ConfigError as error:
            raise SpeechProviderError(str(error), unavailable=True) from error
        try:
            response = self._client.post(
                provider.url,
                json=self.request_body(text, voice_name),
                headers={API_KEY_HEADER: key},
            )
        except httpx2.HTTPError as error:
            raise SpeechProviderError(f"request failed: {error!r}") from error
        if response.status_code != 200:
            # Google's body says why: a bad key, an unknown voice.
            raise SpeechProviderError(
                f"answered {response.status_code}: {response.text[:1000]}"
            )
        try:
            audio = base64.b64decode(response.json()["audioContent"], validate=True)
        except (ValueError, KeyError, TypeError) as error:
            raise SpeechProviderError(f"answer has no audio: {error!r}") from error
        if not audio:
            raise SpeechProviderError("answer has empty audio")
        return audio

    def close(self) -> None:
        self._client.close()
