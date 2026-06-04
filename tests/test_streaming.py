from pathlib import Path

from fastapi import Request

from hometv.streaming import stream_file


def test_stream_file_range(tmp_path: Path) -> None:
    path = tmp_path / "sample.mp4"
    path.write_bytes(b"0123456789")
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/",
            "headers": [(b"range", b"bytes=2-5")],
            "query_string": b"",
        }
    )
    response = stream_file(path, request)
    assert response.status_code == 206
    assert response.headers["Content-Range"] == "bytes 2-5/10"

