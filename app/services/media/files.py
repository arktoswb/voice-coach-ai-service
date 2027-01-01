"""A media file in memory, and the error for bytes that are not one."""

from dataclasses import dataclass


class InvalidMediaError(ValueError):
    """The bytes are not an image or a video of the kind asked for."""


@dataclass(frozen=True)
class MediaFile:
    data: bytes
    content_type: str
