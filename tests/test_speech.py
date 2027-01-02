import base64
import json
import logging
import os
from pathlib import Path

import httpx2
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.core.config import REPO_ROOT, AppConfig
from app.services.speech.cache import SpeechCache
from app.services.speech.google import API_KEY_HEADER, GoogleSpeech, SpeechProviderError
from app.services.telemetry.store import TelemetryStore
from tests.fakes import FakeSynthesizer, load_module


def _login(client: TestClient, headers: dict[str, str]) -> dict[str, str]:
    response = client.post("/users", json={"name": "Anna"}, headers=headers)
    assert response.status_code == 201, response.text
    return {**headers, "Authorization": f"Bearer {response.json()['token']}"}


def test_integration_script(
    client: TestClient, config: AppConfig, synthesizer: FakeSynthesizer
) -> None:
    script = load_module(REPO_ROOT / "scripts" / "integration_tests" / "speech.py")
    script.run(client, config)
    assert len(synthesizer.calls) == 1


def test_voices_come_from_the_catalog(
    client: TestClient, headers: dict[str, str], config: AppConfig
) -> None:
    body = client.get("/content/voices", headers=headers).json()
    catalog = config.coach_voices
    assert body == {
        "default": catalog.default,
        "voices": [{"id": v.id, "name": v.display_name} for v in catalog.voices],
    }


def test_speech_uses_the_voice_name_and_cache(
    client: TestClient,
    headers: dict[str, str],
    config: AppConfig,
    synthesizer: FakeSynthesizer,
    telemetry_store: TelemetryStore,
) -> None:
    auth = _login(client, headers)
    voice_id = config.coach_voices.ids[0]
    voice_name = config.speech.provider.voice_name(voice_id)
    for text in ["  Breathe in. ", "Breathe in."]:
        response = client.post(
            "/speech", json={"text": text, "voice_id": voice_id}, headers=auth
        )
        assert response.status_code == 200
        assert response.content == f"audio:{voice_name}:Breathe in.".encode()
    assert synthesizer.calls == [("Breathe in.", voice_name)]
    # The cached answer, which costs nothing, sends no event.
    generated = [
        r.event_data for r in telemetry_store.read() if r.event == "speech_generated"
    ]
    assert generated == [{"voice_id": voice_id, "character_count": 11}]


def test_another_voice_is_not_answered_from_the_cache(
    client: TestClient,
    headers: dict[str, str],
    config: AppConfig,
    synthesizer: FakeSynthesizer,
) -> None:
    auth = _login(client, headers)
    for voice_id in config.coach_voices.ids[:2]:
        client.post("/speech", json={"text": "Go", "voice_id": voice_id}, headers=auth)
    assert len(synthesizer.calls) == 2


@pytest.mark.parametrize(
    ("unavailable", "answer"), [(True, "unavailable"), (False, "provider_failed")]
)
def test_provider_failures_are_answered_and_logged(
    client: TestClient,
    headers: dict[str, str],
    config: AppConfig,
    synthesizer: FakeSynthesizer,
    caplog: pytest.LogCaptureFixture,
    unavailable: bool,
    answer: str,
) -> None:
    auth = _login(client, headers)
    synthesizer.error = SpeechProviderError("down", unavailable=unavailable)
    voice_id = config.coach_voices.default
    with caplog.at_level(logging.DEBUG):
        response = client.post(
            "/speech", json={"text": "Go", "voice_id": voice_id}, headers=auth
        )
    expected = getattr(config.speech.answers, answer)
    assert response.status_code == expected.status
    assert response.json()["error"]["code"] == expected.code
    [record] = [r for r in caplog.records if "Text to speech failed" in r.message]
    assert record.levelname == config.speech.provider.failure_log_level


def test_cache_off_calls_the_provider_each_time(
    config: AppConfig, telemetry_store: TelemetryStore, headers: dict[str, str]
) -> None:
    from app.main import create_app

    cache = config.speech.cache.model_copy(update={"enabled": False})
    off = config.model_copy(
        update={"speech": config.speech.model_copy(update={"cache": cache})}
    )
    fake = FakeSynthesizer()
    with TestClient(create_app(off, telemetry_store, synthesizer=fake)) as client:
        auth = _login(client, headers)
        for _ in range(2):
            client.post(
                "/speech",
                json={"text": "Go", "voice_id": config.coach_voices.default},
                headers=auth,
            )
    assert len(fake.calls) == 2


def test_cache_deletes_the_least_recently_used(tmp_path: Path) -> None:
    cache = SpeechCache(tmp_path, max_bytes=10)
    cache.put("a", b"1234")
    cache.put("b", b"1234")
    old = 1_000_000_000
    os.utime(tmp_path / "a.audio", (old, old))
    os.utime(tmp_path / "b.audio", (old + 1, old + 1))
    assert cache.get("a") == b"1234"  # now the most recently used
    cache.put("c", b"1234")
    assert cache.get("b") is None
    assert cache.get("a") == b"1234"
    assert cache.get("c") == b"1234"


def _with_key(config: AppConfig) -> AppConfig:
    name = config.speech.provider.api_key_secret
    secrets = config.secrets.model_copy(update={name: SecretStr("k-1")})
    return config.model_copy(update={"secrets": secrets})


def test_google_call(config: AppConfig) -> None:
    sent: list[httpx2.Request] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        audio = base64.b64encode(b"mp3").decode()
        return httpx2.Response(200, json={"audioContent": audio})

    google = GoogleSpeech(_with_key(config), transport=httpx2.MockTransport(answer))
    assert google.synthesize("Hi", "voice-a") == b"mp3"
    [request] = sent
    provider = config.speech.provider
    assert str(request.url) == provider.url
    assert request.headers[API_KEY_HEADER] == "k-1"
    assert "k-1" not in str(request.url)
    assert json.loads(request.content) == google.request_body("Hi", "voice-a")
    assert google.request_body("Hi", "voice-a")["voice"] == {
        "languageCode": provider.language_code,
        "name": "voice-a",
    }


@pytest.mark.parametrize(
    "response",
    [
        httpx2.Response(403, json={"error": {"message": "bad key"}}),
        httpx2.Response(200, json={}),
        httpx2.Response(200, json={"audioContent": ""}),
    ],
    ids=["error-status", "no-audio", "empty-audio"],
)
def test_google_failures(config: AppConfig, response: httpx2.Response) -> None:
    google = GoogleSpeech(
        _with_key(config), transport=httpx2.MockTransport(lambda _: response)
    )
    with pytest.raises(SpeechProviderError) as raised:
        google.synthesize("Hi", "voice-a")
    assert not raised.value.unavailable


def test_google_without_key_is_unavailable(config: AppConfig) -> None:
    def never(request: httpx2.Request) -> httpx2.Response:
        raise AssertionError("no call without a key")

    google = GoogleSpeech(config, transport=httpx2.MockTransport(never))
    with pytest.raises(SpeechProviderError) as raised:
        google.synthesize("Hi", "voice-a")
    assert raised.value.unavailable


@pytest.mark.parametrize("broken", ["get", "put"])
def test_cache_failures_are_logged_and_the_audio_still_served(
    client: TestClient,
    headers: dict[str, str],
    config: AppConfig,
    synthesizer: FakeSynthesizer,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    broken: str,
) -> None:
    def fail(*_: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(SpeechCache, broken, fail)
    auth = _login(client, headers)
    voice_id = config.coach_voices.default
    with caplog.at_level(logging.DEBUG):
        response = client.post(
            "/speech", json={"text": "Go", "voice_id": voice_id}, headers=auth
        )
    assert response.status_code == 200
    voice_name = config.speech.provider.voice_name(voice_id)
    assert response.content == f"audio:{voice_name}:Go".encode()
    assert synthesizer.calls == [("Go", voice_name)]
    [record] = [r for r in caplog.records if "Speech cache" in r.message]
    assert record.levelname == config.speech.cache.failure_log_level


def test_a_failed_write_leaves_no_temporary_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*_: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(OSError):
        SpeechCache(tmp_path, max_bytes=10).put("a", b"1234")
    assert list(tmp_path.iterdir()) == []
