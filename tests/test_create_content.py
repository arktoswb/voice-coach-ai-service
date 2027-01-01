"""scripts/create_content/, with a faked OpenAI client."""

import base64
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import openai
import pytest
from openai.types import Image, ImagesResponse

from app.core.config import REPO_ROOT, AppConfig
from tests.fakes import load_module


@pytest.fixture
def script() -> Any:
    return load_module(REPO_ROOT / "scripts" / "create_content" / "reference_images.py")


class FakeImages:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.error: openai.OpenAIError | None = None

    def _answer(self, name: str, params: dict[str, Any]) -> ImagesResponse:
        self.calls.append((name, params))
        if self.error is not None:
            raise self.error
        data = base64.b64encode(name.encode()).decode()
        return ImagesResponse(created=1, data=[Image(b64_json=data)])

    def generate(self, **params: Any) -> ImagesResponse:
        return self._answer("generate", params)

    def edit(self, **params: Any) -> ImagesResponse:
        return self._answer("edit", params)


def test_every_default_image_has_its_prompts(script: Any, config: AppConfig) -> None:
    prompts = script.load_prompts()
    themes = {i.id: i.theme for i in config.reference_images.images}
    assert {i: c.theme for i, c in prompts.images.items()} == themes
    assert set(themes.values()) <= set(prompts.themes)


def test_draws_a_character_then_its_outfit(
    script: Any, config: AppConfig, tmp_path: Path
) -> None:
    images = FakeImages()
    client = SimpleNamespace(images=images)
    first = config.reference_images.images[0]
    argv = [first.id, "--out", str(tmp_path)]
    assert script.main(argv, config, client) == 0
    assert [name for name, _ in images.calls] == ["generate", "edit"]
    assert images.calls[1][1]["image"][1] == b"generate"
    assert "${" not in "".join(params["prompt"] for _, params in images.calls)
    assert (tmp_path / f"{first.id}.webp").read_bytes() == b"edit"

    images.calls.clear()
    assert script.main([*argv, "--outfit-only"], config, client) == 0
    [(name, params)] = images.calls
    in_use = config.reference_images.path(first).read_bytes()
    assert (name, params["image"][1]) == ("edit", in_use)


def test_failures_and_bad_arguments(
    script: Any, config: AppConfig, tmp_path: Path
) -> None:
    images = FakeImages()
    client = SimpleNamespace(images=images)
    for argv in ([], ["nope"]):
        assert script.main([*argv, "--out", str(tmp_path)], config, client) == 2
    assert images.calls == []
    images.error = openai.OpenAIError("no")
    first = config.reference_images.images[0].id
    assert script.main([first, "--out", str(tmp_path)], config, client) == 1
    assert list(tmp_path.glob("*.webp")) == []
