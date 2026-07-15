from __future__ import annotations

import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

from hometv import app as app_module
from hometv.database import SCHEMA
from hometv.media import upsert_media
from hometv.transcode import HlsManager

from playback_harness import DummySettings, assert_decoded_frame_is_visible, make_problem_video, probe_streams


def assert_browser_safe_video_segment(path: Path) -> None:
    streams = probe_streams(path)
    video = next(stream for stream in streams if stream["codec_type"] == "video")
    assert video["codec_name"] == "h264"
    assert video["pix_fmt"] == "yuv420p"
    assert_decoded_frame_is_visible(path)


def test_problem_media_is_packaged_once_as_decodable_browser_safe_vod_segments(tmp_path: Path) -> None:
    source = make_problem_video(tmp_path, duration=18)
    manager = HlsManager(DummySettings(tmp_path / "hls"))  # type: ignore[arg-type]

    result = manager.package(901, source)

    assert result["status"] == "ready"
    root = manager.published_root(901)
    assert root is not None
    manifest = root / "video" / "source" / "index.m3u8"
    text = manifest.read_text(encoding="utf-8")
    assert "#EXT-X-PLAYLIST-TYPE:VOD" in text
    assert "#EXT-X-INDEPENDENT-SEGMENTS" in text
    init = manifest.parent / "init.mp4"
    segments = sorted(manifest.parent.glob("segment_*.m4s"))
    assert len(segments) >= 4
    for index, segment in enumerate(segments):
        combined = manifest.parent / f"segment-{index}.probe.mp4"
        combined.write_bytes(init.read_bytes() + segment.read_bytes())
        assert_browser_safe_video_segment(combined)


def test_ready_master_and_assets_are_served_without_on_request_ffmpeg(tmp_path: Path) -> None:
    source = make_problem_video(tmp_path, duration=14)
    manager = HlsManager(DummySettings(tmp_path / "hls"))  # type: ignore[arg-type]
    result = manager.package(1, source)
    version = str(result["version"])

    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    media_id = upsert_media(
        conn,
        {
            "path": str(source),
            "title": "Problem Playback",
            "sort_title": "problem playback",
            "kind": "tv",
            "library": "Downloads",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": source.stat().st_size,
            "duration_seconds": 14.0,
            "audio_tracks": [{"index": 0, "codec": "ac3", "language": "eng"}],
            "hls_status": "ready",
            "hls_version": version,
            "source": "scan",
        },
    )
    assert media_id == 1
    conn.commit()
    previous_hls = app_module.hls
    app_module.hls = manager

    def override_db():
        yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        client = TestClient(app_module.app)
        client.post("/api/auth/register", json={"username": "playback-regression", "password": "correct horse battery staple"})
        for position in [0, 5, 11]:
            response = client.post(f"/api/media/{media_id}/hls/start", params={"start_seconds": position})
            assert response.status_code == 200
            payload = response.json()
            assert payload["ready"] is True
            assert payload["start_seconds"] == 0
            assert payload["manifest"] == f"{version}/master.m3u8"

        master_response = client.get(f"/api/media/{media_id}/hls/{version}/master.m3u8")
        assert master_response.status_code == 200
        assert "#EXT-X-STREAM-INF" in master_response.text
        assert master_response.headers["cache-control"] == "private, max-age=31536000, immutable"
        head = client.head(f"/api/media/{media_id}/hls/{version}/master.m3u8")
        assert head.status_code == 200
        assert client.get(f"/api/media/{media_id}/stream").status_code == 404
        assert not manager.processes
    finally:
        app_module.hls = previous_hls
        app_module.app.dependency_overrides.clear()
        conn.close()
