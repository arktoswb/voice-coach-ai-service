"""Making a clip of a video, with tiny pictures."""

import io

import av
import pytest
from PIL import Image, ImageChops

from app.core.config import AppConfig, MediaKind, VideoRoute
from app.services.media.files import InvalidMediaError, MediaFile
from app.services.media.video import background_color, first_frame, to_clip
from tests.fakes import image_bytes


@pytest.fixture
def route(config: AppConfig) -> VideoRoute:
    routes = config.providers.routes.image_routes.values()
    found = next(r for r in routes if isinstance(r, VideoRoute))
    return found.model_copy(
        update={
            "clip_size": 48,
            "still_motion": 0.1,
            "still_frames": 1,
            "background_same": 10,
            "background_other": 24,
        }
    )


def _near(pixel: object, color: tuple[int, int, int]) -> bool:
    assert isinstance(pixel, tuple)
    return all(abs(a - b) < 30 for a, b in zip(pixel, color, strict=True))


def _reference() -> MediaFile:
    """A red square in the middle of green."""
    image = Image.new("RGB", (100, 100), (0, 160, 0))
    image.paste((200, 0, 0), (20, 20, 80, 80))
    buffer = io.BytesIO()
    image.save(buffer, "WEBP", lossless=True)
    return MediaFile(buffer.getvalue(), "image/webp")


def test_a_clip_is_the_silent_middle_square(route: VideoRoute) -> None:
    video_bytes = image_bytes(MediaKind.VIDEO)
    clip = to_clip(video_bytes, route, (255, 0, 0))
    with av.open(io.BytesIO(clip), "r") as video:
        assert not video.streams.audio
        frames = [f.to_image() for f in video.decode(video=0)]
    assert [f.size for f in frames] == [(48, 48)] * 3
    assert _near(first_frame(clip).getpixel((24, 24)), (255, 0, 0))
    assert _near(frames[-1].getpixel((24, 24)), (0, 0, 255))


def test_what_is_not_a_video_is_refused(route: VideoRoute) -> None:
    for data in (b"", b"no video", image_bytes(MediaKind.VIDEO)[:200]):
        with pytest.raises(InvalidMediaError):
            to_clip(data, route, (0, 0, 0))


def _patchy_video() -> bytes:
    """A red square on a green background with patches slightly off it."""
    image = Image.new("RGB", (128, 128), (0, 120, 0))
    image.paste((6, 126, 6), (8, 8, 40, 60))
    image.paste((200, 0, 0), (48, 48, 80, 80))
    buffer = io.BytesIO()
    with av.open(buffer, "w", format="mp4") as video:
        stream = video.add_stream("libx264", rate=24, options={"crf": "1"})
        stream.codec_context.width, stream.codec_context.height = image.size
        stream.codec_context.pix_fmt = "yuv420p"
        for _ in range(12):
            video.mux(stream.encode(av.VideoFrame.from_image(image)))
        video.mux(stream.encode(None))
    return buffer.getvalue()


def test_the_background_becomes_the_references_one_color(route: VideoRoute) -> None:
    color = background_color(_reference())
    assert color == (0, 160, 0)
    clip = to_clip(_patchy_video(), route, color)
    frame = first_frame(clip)
    patch, plain = frame.getpixel((8, 12)), frame.getpixel((42, 42))
    assert patch == plain
    assert _near(plain, color)
    assert _near(frame.getpixel((24, 24)), (200, 0, 0))


def test_a_clip_plays_faster(route: VideoRoute) -> None:
    clip = to_clip(_patchy_video(), route, (0, 0, 0))
    with av.open(io.BytesIO(clip), "r") as video:
        rate = video.streams.video[0].average_rate
        assert len(list(video.decode(video=0))) == 12
    assert rate is not None
    assert float(rate) == pytest.approx(24 * route.clip_speed, rel=0.02)


def _standing_then_moving(jump: bool = False) -> bytes:
    """10 still frames, 6 in which a square moves, and 10 still ones. With jump
    the whole picture changes color in one of the 6."""
    buffer = io.BytesIO()
    with av.open(buffer, "w", format="mp4") as video:
        stream = video.add_stream("libx264", rate=24, options={"crf": "1"})
        stream.codec_context.width = stream.codec_context.height = 128
        stream.codec_context.pix_fmt = "yuv420p"
        for left in [0] * 10 + [10, 20, 30, 40, 50, 60] + [60] * 10:
            image = Image.new("RGB", (128, 128), (0, 120, 0))
            image.paste((250, 250, 250), (left + 16, 48, left + 48, 80))
            if jump and left == 30:
                image = ImageChops.invert(image)
            video.mux(stream.encode(av.VideoFrame.from_image(image)))
        video.mux(stream.encode(None))
    return buffer.getvalue()


@pytest.mark.parametrize("jump", [False, True])
def test_standing_still_at_the_ends_is_cut(route: VideoRoute, jump: bool) -> None:
    video_bytes = _standing_then_moving(jump)
    clip = to_clip(video_bytes, route, (0, 120, 0))
    with av.open(io.BytesIO(clip), "r") as video:
        count = len(list(video.decode(video=0)))
    # The last still one, the six, and one more at each end.
    assert count == 9
