"""Text to speech, by the speech config: checks the text and the coach voice,
answers from the cache when it can, and calls the provider otherwise.

A cache key covers everything that changes the audio: the text, the provider's
voice name and the provider settings. Changing a setting in the config makes
new keys, and the old files age out. Errors are raised as ApiError with the
answers of the speech config; provider failures are logged at the configured
level.
"""

import hashlib
import json
import logging
from dataclasses import dataclass

from app.core.config import AppConfig
from app.core.errors import ApiError
from app.services.speech.cache import SpeechCache
from app.services.speech.google import SpeechProviderError, Synthesizer

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Spoken:
    audio: bytes
    content_type: str
    # Whether the audio came from the cache, with no provider call.
    cached: bool
    # The text spoken, after stripping.
    text: str


class SpeechService:
    def __init__(self, config: AppConfig, synthesizer: Synthesizer) -> None:
        self._config = config
        self._synthesizer = synthesizer
        cache = config.speech.cache
        self._cache = (
            SpeechCache(cache.path, cache.max_bytes) if cache.enabled else None
        )

    def _key(self, text: str, voice_name: str) -> str:
        provider = self._config.speech.provider
        what = {
            "text": text,
            "voice_name": voice_name,
            "language_code": provider.language_code,
            "audio_encoding": provider.audio_encoding,
            "speaking_rate": provider.speaking_rate,
        }
        encoded = json.dumps(what, sort_keys=True).encode()
        return hashlib.sha256(encoded).hexdigest()

    def speak(self, text: str, voice_id: str) -> Spoken:
        speech = self._config.speech
        answers = speech.answers
        text = text.strip()
        if not 1 <= len(text) <= speech.text.max_length:
            raise ApiError(answers.text_invalid, max_length=speech.text.max_length)
        voices = self._config.coach_voices.ids
        if voice_id not in voices:
            raise ApiError(answers.voice_unknown, accepted=voices)
        content_type = speech.provider.audio_content_type
        voice_name = speech.provider.voice_name(voice_id)
        key = self._key(text, voice_name)
        cached = self._cached(key)
        if cached is not None:
            return Spoken(cached, content_type, cached=True, text=text)
        try:
            audio = self._synthesizer.synthesize(text, voice_name)
        except SpeechProviderError as error:
            logger.log(
                speech.provider.failure_log_level.number,
                "Text to speech failed for voice %s: %s",
                voice_name,
                error,
            )
            answer = (
                answers.unavailable if error.unavailable else answers.provider_failed
            )
            raise ApiError(answer) from error
        self._store(key, audio)
        return Spoken(audio, content_type, cached=False, text=text)

    # The cache is optional: when the disk fails, as when it is full, the
    # service logs it and goes on as if there were no cache, so playback goes
    # on and audio already paid for is still served.

    def _cached(self, key: str) -> bytes | None:
        if self._cache is None:
            return None
        try:
            return self._cache.get(key)
        except OSError as error:
            self._log_cache_failure("read", error)
            return None

    def _store(self, key: str, audio: bytes) -> None:
        if self._cache is None:
            return
        try:
            self._cache.put(key, audio)
        except OSError as error:
            self._log_cache_failure("write", error)

    def _log_cache_failure(self, action: str, error: OSError) -> None:
        cache = self._config.speech.cache
        logger.log(
            cache.failure_log_level.number,
            "Speech cache %s failed in %s: %s",
            action,
            cache.path,
            error,
        )

    def close(self) -> None:
        self._synthesizer.close()
