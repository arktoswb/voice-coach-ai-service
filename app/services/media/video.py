"""Getting a video model's video ready to show, by the settings of its route.

Video models draw wide frames, so to_clip() keeps the middle square. They also
often begin and end with nothing moving, draw a little slowly, and leave
patches in a plain background, so it cuts the still ends, speeds the rest up
and gives the background one color.
"""

import io
from collections.abc import Iterator
from contextlib import contextmanager
from fractions import Fraction
from statistics import median_low
from typing import cast

import av
from av.video.reformatter import ColorRange, Colorspace
from av.video.stream import VideoStream
from PIL import Image, ImageChops

from app.core.config import VideoRoute
from app.services.media.files import InvalidMediaError, MediaFile

# How far inside the edges the background's color is read, in pixels.
_INSET = 4
# Frames per second of a video that does not say.
_USUAL_RATE = Fraction(24)
# What counts as moved: this much lighter or darker, in frames of this size.
_MOVED = 24
_SMALL = (160, 160)
# The part of the frames that move less than what counts as much movement.
_USUAL_MOST = 0.9


Color = tuple[int, int, int]


def _border_color(image: Image.Image) -> Color:
    """The usual color just inside the image's edges: its plain background."""
    w, h = image.size
    inset = min(_INSET, (min(w, h) - 1) // 2)
    points = [(x, y) for x in range(w) for y in (inset, h - 1 - inset)]
    points += [(x, y) for y in range(h) for x in (inset, w - 1 - inset)]
    pixels = [cast(Color, image.getpixel(p)) for p in points]
    red, green, blue = (median_low(channel) for channel in zip(*pixels, strict=True))
    return red, green, blue


def background_color(picture: MediaFile) -> Color:
    with Image.open(io.BytesIO(picture.data)) as image:
        return _border_color(image.convert("RGB"))


def _flatten(
    image: Image.Image, background: Color, color: Color, route: VideoRoute
) -> Image.Image:
    """The image with everything close to background in the one color."""
    solid = Image.new("RGB", image.size, background)
    red, green, blue = ImageChops.difference(image, solid).split()
    distance = ImageChops.lighter(ImageChops.lighter(red, green), blue)
    same, other = route.background_same, route.background_other
    keep = distance.point(
        [min(max((d - same) * 255 // (other - same), 0), 255) for d in range(256)]
    )
    return Image.composite(image, Image.new("RGB", image.size, color), keep)


@contextmanager
def _decoding(data: bytes) -> Iterator[tuple[VideoStream, Iterator[av.VideoFrame]]]:
    """The video stream and its frames. Raises InvalidMediaError when data is
    not a video, also for what goes wrong while the frames are read."""
    try:
        # Only MP4: left to guess, FFmpeg reads a still image as a video too.
        with av.open(io.BytesIO(data), "r", format="mp4") as source:
            if not source.streams.video:
                raise InvalidMediaError("The file has no video")
            stream = source.streams.video[0]
            yield stream, source.decode(stream)
    except (av.FFmpegError, OSError) as error:
        raise InvalidMediaError(f"Not a readable video: {error}") from error


def _square(frame: av.VideoFrame) -> Image.Image:
    image = frame.to_image()
    side = min(image.size)
    left, top = (image.width - side) // 2, (image.height - side) // 2
    return image.crop((left, top, left + side, top + side))


def _moving_part(data: bytes, route: VideoRoute) -> range:
    """The numbers of the frames to keep: all but the standing still at the
    start and the end. All when nothing moves."""
    motion: list[int] = []
    last: Image.Image | None = None
    with _decoding(data) as (_, frames):
        for frame in frames:
            small = _square(frame).resize(_SMALL, Image.Resampling.BOX).convert("L")
            if last is not None:
                changed = ImageChops.difference(last, small).histogram()
                motion.append(sum(changed[_MOVED:]))
            last = small
    # Not the most: one jump of the picture would make all the rest look still.
    usual = sorted(motion)[int(len(motion) * _USUAL_MOST)] if motion else 0
    limit = usual * route.still_motion
    moving = [i for i, moved in enumerate(motion) if moved > limit]
    count = len(motion) + 1
    if not moving:
        return range(count)
    # motion[i] is between frames i and i + 1.
    start = max(moving[0] - route.still_frames, 0)
    return range(start, min(moving[-1] + 2 + route.still_frames, count))


def to_clip(data: bytes, route: VideoRoute, color: Color) -> bytes:
    """The middle square of the video, silent, without the standing still at
    its ends, sped up, on a background of the one color, as MP4
    (H.264). Raises InvalidMediaError."""
    speed = Fraction(route.clip_speed).limit_denominator(100)
    background: Color | None = None
    kept = _moving_part(data, route)
    out = io.BytesIO()
    size = route.clip_size
    with _decoding(data) as (source, frames), av.open(out, "w", format="mp4") as target:
        stream = target.add_stream(
            "libx264",
            # Every frame is kept, so faster is also smoother.
            rate=(source.average_rate or source.guessed_rate or _USUAL_RATE) * speed,
            options={"crf": str(route.clip_crf)},
        )
        stream.codec_context.width = stream.codec_context.height = size
        stream.codec_context.pix_fmt = "yuv420p"
        # Said in the file, so every player shows the same colors.
        stream.codec_context.colorspace = Colorspace.ITU709
        stream.codec_context.color_range = ColorRange.MPEG
        empty = True
        for number, frame in enumerate(frames):
            if number not in kept:
                continue
            empty = False
            square = _square(frame).resize((size, size), Image.Resampling.LANCZOS)
            if background is None:
                background = _border_color(square)
            square = _flatten(square, background, color, route)
            made = av.VideoFrame.from_image(square).reformat(
                format="yuv420p",
                dst_colorspace=Colorspace.ITU709,
                dst_color_range=ColorRange.MPEG,
            )
            target.mux(stream.encode(made))
        if empty:
            raise InvalidMediaError("The video has no frames")
        target.mux(stream.encode(None))
    return out.getvalue()


def first_frame(data: bytes) -> Image.Image:
    """Raises InvalidMediaError."""
    with _decoding(data) as (_, frames):
        for frame in frames:
            return frame.to_image()
    raise InvalidMediaError("The video has no frames")
