"""Fakes and helpers shared by tests."""

import importlib.util
from pathlib import Path
from typing import Any

from app.services.agents.providers import ProviderAnswer, ProviderError, ProviderRequest


class FakeProvider:
    """Answers with a fixed text, or raises, and keeps every request. errors
    are raised first, one per request; then error, if set, on every request."""

    def __init__(self, text: str = '{"answer": "Because."}') -> None:
        self.text = text
        self.errors: list[ProviderError] = []
        self.error: ProviderError | None = None
        self.requests: list[ProviderRequest] = []

    def complete(self, request: ProviderRequest) -> ProviderAnswer:
        self.requests.append(request)
        if self.errors:
            raise self.errors.pop(0)
        if self.error is not None:
            raise self.error
        return ProviderAnswer(text=self.text, tokens_input=11, tokens_output=3)


def load_module(path: Path) -> Any:
    """A script or tool that is not in a package, imported from its file."""
    spec = importlib.util.spec_from_file_location(path.stem, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module
