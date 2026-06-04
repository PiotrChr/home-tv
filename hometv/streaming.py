from __future__ import annotations

import mimetypes
import re
from collections.abc import Iterator
from pathlib import Path

from fastapi import HTTPException, Request
from fastapi.responses import StreamingResponse


CHUNK_SIZE = 1024 * 1024


def stream_file(path: Path, request: Request) -> StreamingResponse:
    if not path.exists() or not path.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    file_size = path.stat().st_size
    range_header = request.headers.get("range")
    content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"

    if not range_header:
        headers = {"Content-Length": str(file_size), "Accept-Ranges": "bytes"}
        return StreamingResponse(
            _read_range(path, 0, file_size - 1),
            media_type=content_type,
            headers=headers,
        )

    match = re.match(r"bytes=(\d*)-(\d*)", range_header)
    if not match:
        raise HTTPException(status_code=416, detail="Invalid range")
    start_raw, end_raw = match.groups()
    start = int(start_raw) if start_raw else 0
    end = int(end_raw) if end_raw else file_size - 1
    if start >= file_size or end < start:
        raise HTTPException(status_code=416, detail="Invalid range")
    end = min(end, file_size - 1)
    length = end - start + 1
    headers = {
        "Content-Range": f"bytes {start}-{end}/{file_size}",
        "Content-Length": str(length),
        "Accept-Ranges": "bytes",
    }
    return StreamingResponse(
        _read_range(path, start, end),
        status_code=206,
        media_type=content_type,
        headers=headers,
    )


def _read_range(path: Path, start: int, end: int) -> Iterator[bytes]:
    with path.open("rb") as handle:
        handle.seek(start)
        remaining = end - start + 1
        while remaining > 0:
            chunk = handle.read(min(CHUNK_SIZE, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk

