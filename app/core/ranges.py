"""Answering part of a file. Safari plays a video only from a server that
answers Range requests, and Starlette does so only for files on disk."""

import re
from collections.abc import Mapping

from fastapi import Response

_RANGE = re.compile(r"bytes=(\d*)-(\d*)")


def ranged_response(
    data: bytes,
    content_type: str,
    range_header: str | None,
    headers: Mapping[str, str] | None = None,
) -> Response:
    """The data, or the one range of it asked for. A header that is malformed
    or asks for several ranges is ignored, as HTTP allows."""
    all_headers = {**(headers or {}), "Accept-Ranges": "bytes"}
    size = len(data)
    match = _RANGE.fullmatch(range_header.strip()) if range_header else None
    if match is None or match.groups() == ("", ""):
        return Response(data, media_type=content_type, headers=all_headers)
    first, last = match.groups()
    if first:
        start, end = int(first), min(int(last), size - 1) if last else size - 1
        if last and int(last) < start:
            return Response(data, media_type=content_type, headers=all_headers)
    else:
        start, end = max(size - int(last), 0), size - 1
    if start > end:
        return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
    all_headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    return Response(data[start : end + 1], 206, all_headers, content_type)
