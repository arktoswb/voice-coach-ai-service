"""Fakes and helpers shared by tests."""

import importlib.util
import io
from collections.abc import Callable
from pathlib import Path
from typing import Any

import av
from PIL import Image

from app.core.config import MediaKind
from app.services.agents.providers import (
    DrawnAnswer,
    ImageRequest,
    ProviderAnswer,
    ProviderError,
    ProviderRequest,
    VideoRequest,
)
from app.services.speech.google import SpeechProviderError


def image_bytes(kind: MediaKind) -> bytes:
    """A tiny WebP, or a wide video with sound: a red square in the middle of
    blue, then all blue."""
    buffer = io.BytesIO()
    if kind is MediaKind.IMAGE:
        Image.new("RGB", (16, 16), "red").save(buffer, "WEBP")
        return buffer.getvalue()
    blue = Image.new("RGB", (128, 64), "blue")
    first = blue.copy()
    first.paste("red", (32, 0, 96, 64))
    with av.open(buffer, "w", format="mp4") as video:
        pictures = video.add_stream("libx264", rate=24)
        pictures.codec_context.width, pictures.codec_context.height = blue.size
        pictures.codec_context.pix_fmt = "yuv420p"
        sound = video.add_stream("aac", rate=8000)
        for image in (first, blue, blue):
            video.mux(pictures.encode(av.VideoFrame.from_image(image)))
        video.mux(pictures.encode(None))
        silence = av.AudioFrame(format="fltp", layout="mono", samples=1024)
        silence.sample_rate = 8000
        for plane in silence.planes:
            plane.update(bytes(plane.buffer_size))
        video.mux(sound.encode(silence))
        video.mux(sound.encode(None))
    return buffer.getvalue()


class FakeProvider:
    """Answers with a fixed text, or raises, and keeps every request. errors
    are raised first, one per request; then error, if set, on every request.
    texts answers by the name of the request's output schema, before text; it
    starts with a movement for the step videos.
    before_answer, if set, runs first on every request, as if the provider
    took that long. Draws a tiny image or video, or image, if set."""

    def __init__(self, text: str = '{"answer": "Because."}') -> None:
        self.text = text
        self.texts = {
            "StepMovement": '{"movement": "Goes down.", "seconds": 4, "pace": "fast"}'
        }
        self.errors: list[ProviderError] = []
        self.error: ProviderError | None = None
        self.before_answer: Callable[[], object] | None = None
        self.requests: list[ProviderRequest] = []
        self.image: bytes | None = None
        self.drawings: list[ImageRequest | VideoRequest] = []

    def _before_answer(self) -> None:
        if self.before_answer is not None:
            self.before_answer()
        if self.errors:
            raise self.errors.pop(0)
        if self.error is not None:
            raise self.error

    def complete(self, request: ProviderRequest) -> ProviderAnswer:
        self.requests.append(request)
        self._before_answer()
        text = self.texts.get(request.output_schema.__name__, self.text)
        return ProviderAnswer(text=text, tokens_input=11, tokens_output=3)

    def film(self, request: VideoRequest) -> DrawnAnswer:
        return self._draw(request)

    def draw(self, request: ImageRequest) -> DrawnAnswer:
        return self._draw(request)

    def _draw(self, request: ImageRequest | VideoRequest) -> DrawnAnswer:
        self.drawings.append(request)
        self._before_answer()
        data = self.image if self.image is not None else image_bytes(request.route.kind)
        return DrawnAnswer(data=data, tokens_input=11, tokens_output=3)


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
