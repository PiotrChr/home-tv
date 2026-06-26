from __future__ import annotations

import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

from hometv import app as app_module
from hometv.database import SCHEMA
from hometv.media import upsert_media
from hometv.transcode import HlsManager

from playback_harness import (
    DummySettings,
    assert_browser_safe_segment,
    first_segment_path,
    make_problem_video,
    wait_for_file,
)


def stop_hls_processes(manager: HlsManager) -> None:
    for key in list(manager.processes):
        manager._stop_process(key)  # noqa: SLF001 - tests must clean up spawned ffmpeg processes.


def test_problem_media_hls_seeks_are_decodable_browser_safe_segments(tmp_path: Path) -> None:
    source = make_problem_video(tmp_path, duration=18)
    manager = HlsManager(DummySettings(tmp_path / "hls"))  # type: ignore[arg-type]
    media_id = 901

    try:
        for position in [0, 4, 9, 13]:
            result = manager.start(
                media_id,
                source,
                audio_track=0,
                start_seconds=position,
                expected_duration_seconds=18,
            )
            assert result["status"] in {"started", "running", "ready"}
            assert manager.wait_for_manifest(media_id, 0, position, seconds=15)
            manifest = manager.manifest_path(media_id, 0, position)
            wait_for_file(manifest)
            assert "#EXT-X-PLAYLIST-TYPE:EVENT" in manifest.read_text(errors="ignore")
            assert_browser_safe_segment(first_segment_path(manifest))
    finally:
        stop_hls_processes(manager)


def test_optimized_vod_cache_serves_seek_starts_without_new_transient_streams(tmp_path: Path) -> None:
    source = make_problem_video(tmp_path, duration=14)
    manager = HlsManager(DummySettings(tmp_path / "hls"))  # type: ignore[arg-type]

    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    try:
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
                "audio_tracks": [{"index": 0, "codec": "ac3", "language": "eng", "label": "ENG · AC3 · 6ch"}],
                "playback_optimization_candidate": 1,
                "playback_optimization_reason": "AC3 audio requires HLS",
                "source": "scan",
            },
        )
        conn.commit()

        result = manager.start(media_id, source, expected_duration_seconds=14, vod=True)
        assert result["status"] == "started"
        proc = manager.processes[manager.process_key(media_id, 0, 0, vod=True)]
        assert proc.wait(timeout=45) == 0
        assert manager.manifest_ready(media_id, 0, 0, 14, require_vod=True)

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
                assert payload["optimized"] is True
                assert payload["start_seconds"] == 0
                assert payload["manifest"] == "optimized/index.m3u8"

            manifest_response = client.get(f"/api/media/{media_id}/hls/optimized/index.m3u8")
            assert manifest_response.status_code == 200
            assert "#EXT-X-PLAYLIST-TYPE:VOD" in manifest_response.text
            manifest = manager.manifest_path(media_id, vod=True)
            assert_browser_safe_segment(first_segment_path(manifest))
            assert all(key[3] == "vod" for key in manager.processes)
        finally:
            app_module.hls = previous_hls
            app_module.app.dependency_overrides.clear()
    finally:
        conn.close()
        stop_hls_processes(manager)
