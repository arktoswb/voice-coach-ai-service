"""Fakes and helpers shared by tests."""

import importlib.util
from collections.abc import Callable
from pathlib import Path
from typing import Any

from app.services.agents.providers import ProviderAnswer, ProviderError, ProviderRequest
from app.services.speech.google import SpeechProviderError


class FakeProvider:
    """Answers with a fixed text, or raises, and keeps every request. errors
    are raised first, one per request; then error, if set, on every request.
    texts answers by the name of the request's output schema, before text.
    before_answer, if set, runs first on every request, as if the provider
    took that long."""

    def __init__(self, text: str = '{"answer": "Because."}') -> None:
        self.text = text
        self.texts: dict[str, str] = {}
        self.errors: list[ProviderError] = []
        self.error: ProviderError | None = None
        self.before_answer: Callable[[], object] | None = None
        self.requests: list[ProviderRequest] = []

    def complete(self, request: ProviderRequest) -> ProviderAnswer:
        self.requests.append(request)
        if self.before_answer is not None:
            self.before_answer()
        if self.errors:
            raise self.errors.pop(0)
        if self.error is not None:
            raise self.error
        text = self.texts.get(request.output_schema.__name__, self.text)
        return ProviderAnswer(text=text, tokens_input=11, tokens_output=3)


class FakeSynthesizer:
    """Answers each text with fake audio that names the voice and text, or
    raises error, if set. Keeps every call as (text, voice_name)."""

    def __init__(self) -> None:
        self.error: SpeechProviderError | None = None
        self.calls: list[tuple[str, str]] = []

    def synthesize(self, text: str, voice_name: str) -> bytes:
        self.calls.append((text, voice_name))
        if self.error is not None:
            raise self.error
        return f"audio:{voice_name}:{text}".encode()

    def close(self) -> None:
        pass


def load_module(path: Path) -> Any:
    """A script or tool that is not in a package, imported from its file."""
    spec = importlib.util.spec_from_file_location(path.stem, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module
