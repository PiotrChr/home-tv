import sqlite3

import pytest
from fastapi.testclient import TestClient

from hometv import app as app_module
from hometv.config import Settings
from hometv.database import SCHEMA
from hometv.media import upsert_media
from hometv.transcode import HlsManager


def test_hls_manager_reads_ffmpeg_conversion_progress(tmp_path) -> None:
    settings = Settings(data_dir=tmp_path / "data")
    manager = HlsManager(settings)
    progress_path = manager.progress_path(42, audio_track=1, vod=True)
    progress_path.parent.mkdir(parents=True, exist_ok=True)
    progress_path.write_text(
        "frame=10\n"
        "out_time_ms=60000000\n"
        "progress=continue\n"
        "frame=20\n"
        "out_time=00:02:30.000000\n"
        "progress=continue\n",
        encoding="utf-8",
    )

    progress = manager.conversion_progress(42, audio_track=1, expected_duration_seconds=300, vod=True)

    assert progress["seconds"] == 150
    assert progress["percent"] == 50
    assert progress["complete"] is False


def test_playback_conversion_eta_seconds_estimates_remaining_tracks() -> None:
    eta = app_module.playback_conversion_eta_seconds(
        track_started_at=100.0,
        now=130.0,
        expected_duration_seconds=300.0,
        converted_seconds=126.0,
        track_number=1,
        track_total=2,
    )

    assert eta == pytest.approx(112.857142, rel=0.001)


def test_series_playback_conversion_aggregate_includes_progress_and_eta() -> None:
    state = app_module.aggregate_playback_conversion_state(
        [
            {"playback_conversion": {"status": "ready"}},
            {
                "playback_conversion": {
                    "status": "running",
                    "track_current": 1,
                    "track_total": 2,
                    "percent": 50.0,
                    "eta_seconds": 120.0,
                }
            },
            {"playback_conversion": {"status": "queued"}},
        ]
    )

    assert state is not None
    assert state["status"] == "running"
    assert state["current"] == 1
    assert state["total"] == 3
    assert state["percent"] == pytest.approx(41.666666, rel=0.001)
    assert state["eta_seconds"] == 120.0
    assert "1/3" in state["detail"]


def test_current_playback_survives_pause_and_clears_on_stop() -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    media_id = upsert_media(
        conn,
        {
            "path": "/movies/example.mkv",
            "title": "Example Movie",
            "sort_title": "example movie",
            "kind": "movie",
            "library": "Movies",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": 10,
            "source": "scan",
        },
    )
    conn.commit()

    def override_db():
        yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        client = TestClient(app_module.app)
        register = client.post(
            "/api/auth/register",
            json={"username": "playbackuser", "password": "correct horse battery staple"},
        )
        assert register.status_code == 200

        start = client.put(
            f"/api/media/{media_id}/progress",
            json={"position_seconds": 31, "duration_seconds": 120, "event": "start"},
        )
        assert start.status_code == 200

        current = client.get("/api/playback/current").json()["item"]
        assert current["id"] == media_id
        assert current["progress_seconds"] == 31
        assert current["playback_status"] == "active"

        pause = client.put(
            f"/api/media/{media_id}/progress",
            json={"position_seconds": 44, "duration_seconds": 120, "event": "pause"},
        )
        assert pause.status_code == 200
        paused = client.get("/api/dashboard").json()["current_playback"]
        assert paused["id"] == media_id
        assert paused["progress_seconds"] == 44
        assert paused["playback_status"] == "paused"

        stop = client.put(
            f"/api/media/{media_id}/progress",
            json={"position_seconds": 45, "duration_seconds": 120, "event": "stop"},
        )
        assert stop.status_code == 200
        assert client.get("/api/playback/current").json()["item"] is None

        dashboard = client.get("/api/dashboard").json()
        assert dashboard["now_playing"] is None
        assert dashboard["current_playback"] is None
        assert dashboard["resume_items"][0]["id"] == media_id
        assert dashboard["resume_items"][0]["progress_seconds"] == 45

        stored = client.get(f"/api/media/{media_id}/progress").json()
        assert stored["position_seconds"] == 45
        assert stored["completed"] == 0
    finally:
        app_module.app.dependency_overrides.clear()
        conn.close()


def test_media_detail_backfills_audio_tracks_and_hls_uses_selected_track(monkeypatch) -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    media_id = upsert_media(
        conn,
        {
            "path": "/movies/multiaudio.mkv",
            "title": "Multi Audio",
            "sort_title": "multi audio",
            "kind": "movie",
            "library": "Movies",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": 10,
            "source": "scan",
        },
    )
    conn.commit()
    audio_tracks = [
        {"index": 0, "stream_index": 1, "label": "English", "language": "eng", "default": True},
        {"index": 1, "stream_index": 2, "label": "Polish", "language": "pol", "default": False},
    ]
    monkeypatch.setattr(
        app_module,
        "probe_media",
        lambda path: {"duration_seconds": 100.0, "width": 1280, "height": 720, "audio_tracks": audio_tracks},
    )
    hls_calls = []

    def fake_hls_start(media_id_arg, source, audio_track=0, start_seconds=0, expected_duration_seconds=None):
        hls_calls.append((media_id_arg, str(source), audio_track, start_seconds, expected_duration_seconds))
        return {
            "media_id": media_id_arg,
            "audio_track": audio_track,
            "start_seconds": start_seconds,
            "status": "started",
            "ready": False,
        }

    monkeypatch.setattr(app_module.hls, "start", fake_hls_start)
    monkeypatch.setattr(app_module.hls, "wait_for_manifest", lambda *args, **kwargs: True)

    def override_db():
        yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        client = TestClient(app_module.app)
        client.post("/api/auth/register", json={"username": "audio-user", "password": "correct horse battery staple"})

        detail = client.get(f"/api/media/{media_id}").json()
        assert detail["audio_tracks"] == audio_tracks
        stored = conn.execute("SELECT audio_tracks FROM media WHERE id = ?", (media_id,)).fetchone()["audio_tracks"]
        assert "Polish" in stored

        hls = client.post(f"/api/media/{media_id}/hls/start", params={"audio_track": 1})
        assert hls.status_code == 200
        assert hls.json()["manifest"] == "audio-1/index.m3u8"
        assert hls_calls == [(media_id, "/movies/multiaudio.mkv", 1, 0, 100.0)]

        seek_hls = client.post(f"/api/media/{media_id}/hls/start", params={"audio_track": 1, "start_seconds": 125})
        assert seek_hls.status_code == 200
        assert seek_hls.json()["manifest"] == "audio-1/from-125/index.m3u8"
        assert hls_calls[-1] == (media_id, "/movies/multiaudio.mkv", 1, 125, 100.0)
        assert app_module.parse_hls_filename("audio-1/from-125/seg00001.ts") == (1, 125, False, "seg00001.ts")
        assert app_module.parse_hls_filename("audio-1/optimized/seg00001.ts") == (1, 0, True, "seg00001.ts")
        assert app_module.hls_manifest_filename(0, 125) == "from-125/index.m3u8"
        assert app_module.hls_manifest_filename(1, 0, optimized=True) == "audio-1/optimized/index.m3u8"

        missing = client.post(f"/api/media/{media_id}/hls/start", params={"audio_track": 2})
        assert missing.status_code == 400
    finally:
        app_module.app.dependency_overrides.clear()
        conn.close()


def test_hls_asset_starts_missing_manifest_with_duration(monkeypatch, tmp_path) -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    media_id = upsert_media(
        conn,
        {
            "path": "/movies/hls-needed.mkv",
            "title": "HLS Needed",
            "sort_title": "hls needed",
            "kind": "movie",
            "library": "Movies",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": 10,
            "duration_seconds": 240.0,
            "source": "scan",
        },
    )
    conn.commit()
    hls_calls = []

    def fake_job_dir(media_id_arg, audio_track=0, start_seconds=0):
        root = tmp_path / str(media_id_arg)
        if audio_track > 0:
            root = root / f"audio-{audio_track}"
        if start_seconds > 0:
            root = root / f"from-{start_seconds}"
        return root

    def fake_hls_start(media_id_arg, source, audio_track=0, start_seconds=0, expected_duration_seconds=None):
        hls_calls.append((media_id_arg, str(source), audio_track, start_seconds, expected_duration_seconds))
        root = fake_job_dir(media_id_arg, audio_track, start_seconds)
        root.mkdir(parents=True, exist_ok=True)
        (root / "index.m3u8").write_text("#EXTM3U\n#EXT-X-ENDLIST\n")
        return {"media_id": media_id_arg, "audio_track": audio_track, "start_seconds": start_seconds, "status": "started", "ready": True}

    monkeypatch.setattr(app_module.hls, "job_dir", fake_job_dir)
    monkeypatch.setattr(app_module.hls, "start", fake_hls_start)
    monkeypatch.setattr(app_module.hls, "wait_for_manifest", lambda *args, **kwargs: True)

    def override_db():
        yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        client = TestClient(app_module.app)
        client.post("/api/auth/register", json={"username": "hls-asset-user", "password": "correct horse battery staple"})

        response = client.get(f"/api/media/{media_id}/hls/index.m3u8")

        assert response.status_code == 200
        assert "#EXTM3U" in response.text
        assert hls_calls == [(media_id, "/movies/hls-needed.mkv", 0, 0, 240.0)]
    finally:
        app_module.app.dependency_overrides.clear()
        conn.close()


def test_hls_start_prefers_existing_optimized_vod_cache(monkeypatch) -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    media_id = upsert_media(
        conn,
        {
            "path": "/movies/optimized.mkv",
            "title": "Optimized",
            "sort_title": "optimized",
            "kind": "movie",
            "library": "Movies",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": 10,
            "duration_seconds": 600.0,
            "audio_tracks": [
                {"index": 0, "codec": "ac3", "language": "eng", "label": "ENG · AC3 · 6ch"},
                {"index": 1, "codec": "ac3", "language": "pol", "label": "POL · AC3 · 6ch"},
            ],
            "source": "scan",
        },
    )
    conn.commit()
    monkeypatch.setattr(app_module.hls, "manifest_ready", lambda *args, **kwargs: True)

    def fail_start(*args, **kwargs):
        raise AssertionError("optimized VOD cache should be reused for seeks")

    monkeypatch.setattr(app_module.hls, "start", fail_start)

    def override_db():
        yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        client = TestClient(app_module.app)
        client.post("/api/auth/register", json={"username": "optimized-user", "password": "correct horse battery staple"})

        response = client.post(f"/api/media/{media_id}/hls/start", params={"audio_track": 1, "start_seconds": 240})

        assert response.status_code == 200
        assert response.json()["start_seconds"] == 0
        assert response.json()["optimized"] is True
        assert response.json()["manifest"] == "audio-1/optimized/index.m3u8"
    finally:
        app_module.app.dependency_overrides.clear()
        conn.close()


def test_admin_can_queue_playback_conversion_for_all_audio_tracks(monkeypatch) -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    media_id = upsert_media(
        conn,
        {
            "path": "/movies/ac3.mkv",
            "title": "AC3 Movie",
            "sort_title": "ac3 movie",
            "kind": "movie",
            "library": "Movies",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": 10,
            "duration_seconds": 300.0,
            "audio_tracks": [
                {"index": 0, "codec": "ac3", "language": "eng", "label": "ENG · AC3 · 6ch"},
                {"index": 1, "codec": "ac3", "language": "pol", "label": "POL · AC3 · 6ch"},
            ],
            "source": "scan",
        },
    )
    conn.commit()
    hls_calls = []
    manifest_ready: set[tuple[int, int]] = set()

    def fake_hls_start(media_id_arg, source, audio_track=0, start_seconds=0, expected_duration_seconds=None, vod=False):
        hls_calls.append((media_id_arg, str(source), audio_track, start_seconds, expected_duration_seconds, vod))
        manifest_ready.add((media_id_arg, audio_track))
        return {
            "media_id": media_id_arg,
            "audio_track": audio_track,
            "start_seconds": start_seconds,
            "status": "ready",
            "ready": True,
        }

    class InstantThread:
        def __init__(self, target, args=(), kwargs=None, name=None, daemon=None):
            self.target = target
            self.args = args
            self.kwargs = kwargs or {}

        def start(self):
            self.target(*self.args, **self.kwargs)

    monkeypatch.setattr(app_module.hls, "start", fake_hls_start)
    monkeypatch.setattr(
        app_module.hls,
        "manifest_ready",
        lambda media_id_arg, audio_track, *_args, **_kwargs: (media_id_arg, audio_track) in manifest_ready,
    )
    monkeypatch.setattr(app_module, "mark_media_playback_optimization_complete", lambda *args, **kwargs: None)
    monkeypatch.setattr(app_module.threading, "Thread", InstantThread)
    with app_module.PLAYBACK_CONVERSION_JOB_LOCK:
        app_module.PLAYBACK_CONVERSION_JOBS.clear()
    with app_module.BACKEND_EVENT_LOCK:
        app_module.BACKEND_EVENTS.clear()
        app_module.BACKEND_EVENT_SEQUENCE = 0

    def override_db():
        yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        client = TestClient(app_module.app)
        client.post("/api/auth/register", json={"username": "opt-admin", "password": "correct horse battery staple"})

        response = client.post(f"/api/media/{media_id}/optimize-playback")

        assert response.status_code == 200
        assert response.json()["status"] == "queued"
        assert response.json()["audio_tracks"] == 2
        assert hls_calls == [
            (media_id, "/movies/ac3.mkv", 0, 0, 300.0, True),
            (media_id, "/movies/ac3.mkv", 1, 0, 300.0, True),
        ]
        detail = client.get(f"/api/media/{media_id}").json()
        assert detail["playback_conversion"]["status"] == "ready"
        assert detail["playback_conversion"]["current"] == 2
        events = client.get("/api/admin/events").json()["items"]
        assert [event["message"] for event in events] == [
            "Queued playback conversions",
            "Playback conversion started",
            "Playback conversion complete",
        ]
    finally:
        with app_module.PLAYBACK_CONVERSION_JOB_LOCK:
            app_module.PLAYBACK_CONVERSION_JOBS.clear()
        with app_module.BACKEND_EVENT_LOCK:
            app_module.BACKEND_EVENTS.clear()
            app_module.BACKEND_EVENT_SEQUENCE = 0
        app_module.app.dependency_overrides.clear()
        conn.close()


def test_playback_conversion_emits_percent_progress_event(monkeypatch) -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    media_id = upsert_media(
        conn,
        {
            "path": "/movies/ac3-progress.mkv",
            "title": "AC3 Progress Movie",
            "sort_title": "ac3 progress movie",
            "kind": "movie",
            "library": "Movies",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": 10,
            "duration_seconds": 300.0,
            "audio_tracks": [{"index": 0, "codec": "ac3", "language": "eng", "label": "ENG · AC3 · 6ch"}],
            "playback_optimization_candidate": 1,
            "playback_optimization_reason": "AC3 audio may need browser-safe playback cache",
            "source": "scan",
        },
    )
    conn.commit()

    def fake_hls_start(media_id_arg, source, audio_track=0, start_seconds=0, expected_duration_seconds=None, vod=False):
        return {
            "media_id": media_id_arg,
            "audio_track": audio_track,
            "start_seconds": start_seconds,
            "status": "started",
            "ready": False,
        }

    ready = {"value": False}

    def fake_wait(media_id_arg, audio_track, expected_duration_seconds, progress_callback=None):
        if progress_callback:
            progress_callback()
        ready["value"] = True
        return True

    class InstantThread:
        def __init__(self, target, args=(), kwargs=None, name=None, daemon=None):
            self.target = target
            self.args = args
            self.kwargs = kwargs or {}

        def start(self):
            self.target(*self.args, **self.kwargs)

    monkeypatch.setattr(app_module.hls, "start", fake_hls_start)
    monkeypatch.setattr(app_module.hls, "manifest_ready", lambda *args, **kwargs: ready["value"])
    monkeypatch.setattr(app_module.hls, "conversion_progress", lambda *args, **kwargs: {"seconds": 126.0, "percent": 42.0, "complete": False})
    monkeypatch.setattr(app_module, "wait_for_playback_optimization", fake_wait)
    monkeypatch.setattr(app_module, "mark_media_playback_optimization_complete", lambda *args, **kwargs: None)
    monkeypatch.setattr(app_module.threading, "Thread", InstantThread)
    monkeypatch.setattr(app_module, "playback_conversion_eta_seconds", lambda **kwargs: 90.0)
    with app_module.PLAYBACK_CONVERSION_JOB_LOCK:
        app_module.PLAYBACK_CONVERSION_JOBS.clear()
    with app_module.BACKEND_EVENT_LOCK:
        app_module.BACKEND_EVENTS.clear()
        app_module.BACKEND_EVENT_SEQUENCE = 0

    def override_db():
        yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        client = TestClient(app_module.app)
        client.post("/api/auth/register", json={"username": "progress-admin", "password": "correct horse battery staple"})

        response = client.post(f"/api/media/{media_id}/optimize-playback")

        assert response.status_code == 200
        detail = client.get(f"/api/media/{media_id}").json()
        assert detail["playback_conversion"]["status"] == "ready"
        events = client.get("/api/admin/events").json()["items"]
        progress_events = [event for event in events if event["message"] == "Playback conversion progress"]
        assert len(progress_events) == 1
        assert "1/1" in progress_events[0]["detail"]
        assert "42%" in progress_events[0]["detail"]
        assert "ETA" in progress_events[0]["detail"]
        assert progress_events[0]["data"]["percent"] == 42.0
        assert progress_events[0]["data"]["eta_seconds"] == 90.0
        assert progress_events[0]["data"]["estimated_completion_at"]
    finally:
        with app_module.PLAYBACK_CONVERSION_JOB_LOCK:
            app_module.PLAYBACK_CONVERSION_JOBS.clear()
        with app_module.BACKEND_EVENT_LOCK:
            app_module.BACKEND_EVENTS.clear()
            app_module.BACKEND_EVENT_SEQUENCE = 0
        app_module.app.dependency_overrides.clear()
        conn.close()


def test_admin_can_poll_single_title_playback_conversion_status() -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    media_id = upsert_media(
        conn,
        {
            "path": "/movies/american-beauty.mkv",
            "title": "American Beauty",
            "sort_title": "american beauty",
            "kind": "movie",
            "library": "Movies",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": 10,
            "duration_seconds": 300.0,
            "audio_tracks": [{"index": 0, "codec": "ac3", "language": "eng"}],
            "playback_optimization_candidate": 1,
            "playback_optimization_reason": "AC3 audio may need browser-safe playback cache",
            "source": "scan",
        },
    )
    conn.commit()
    with app_module.PLAYBACK_CONVERSION_JOB_LOCK:
        app_module.PLAYBACK_CONVERSION_JOBS.clear()
    app_module.playback_conversion_job_update(
        media_id,
        status="running",
        title="American Beauty",
        detail="Converting audio track 1/1 · 42% · ETA 1m",
        current=0,
        total=1,
        track_current=1,
        track_total=1,
        percent=42.0,
        seconds=126.0,
        eta_seconds=60.0,
        audio_tracks=[0],
        error="",
    )

    def override_db():
        yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        client = TestClient(app_module.app)
        client.post("/api/auth/register", json={"username": "conversion-status-admin", "password": "correct horse battery staple"})

        body = client.get(f"/api/media/{media_id}/playback-conversion").json()

        assert body["media_id"] == media_id
        assert body["status"] == "running"
        assert body["track_current"] == 1
        assert body["track_total"] == 1
        assert body["percent"] == 42.0
        assert body["eta_seconds"] == 60.0
    finally:
        with app_module.PLAYBACK_CONVERSION_JOB_LOCK:
            app_module.PLAYBACK_CONVERSION_JOBS.clear()
        app_module.app.dependency_overrides.clear()
        conn.close()


def test_playback_conversion_candidates_skip_music_duplicates_and_completed(monkeypatch) -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    candidate_id = upsert_media(
        conn,
        {
            "path": "/movies/ac3.mkv",
            "title": "AC3 Movie",
            "sort_title": "ac3 movie",
            "kind": "movie",
            "library": "Movies",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": 10,
            "duration_seconds": 300.0,
            "audio_tracks": [{"index": 0, "codec": "ac3", "language": "eng", "label": "ENG · AC3 · 6ch"}],
            "source": "scan",
        },
    )
    optimized_id = upsert_media(
        conn,
        {
            "path": "/movies/optimized.mkv",
            "title": "Optimized",
            "sort_title": "optimized",
            "kind": "movie",
            "library": "Movies",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": 10,
            "duration_seconds": 300.0,
            "source": "scan",
        },
    )
    duplicate_id = upsert_media(
        conn,
        {
            "path": "/movies/duplicate.mkv",
            "title": "Duplicate",
            "sort_title": "duplicate",
            "kind": "movie",
            "library": "Movies",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": 10,
            "duration_seconds": 300.0,
            "source": "scan",
        },
    )
    upsert_media(
        conn,
        {
            "path": "/music/song.flac",
            "title": "Song",
            "sort_title": "song",
            "kind": "music",
            "library": "Music",
            "container": "flac",
            "mime_type": "audio/flac",
            "size_bytes": 10,
            "source": "scan",
        },
    )
    conn.execute("UPDATE media SET playback_optimized_at = ? WHERE id = ?", (app_module.utcnow(), optimized_id))
    conn.execute("UPDATE media SET duplicate_of_id = ? WHERE id = ?", (candidate_id, duplicate_id))
    conn.commit()
    monkeypatch.setattr(app_module.hls, "manifest_ready", lambda media_id, *_args, **_kwargs: media_id == optimized_id)

    rows = app_module.playback_conversion_candidate_rows(conn)

    assert [row["id"] for row in rows] == [candidate_id]
    conn.close()


def test_playback_conversion_candidates_requeue_missing_alternate_audio_cache(monkeypatch) -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    media_id = upsert_media(
        conn,
        {
            "path": "/movies/multiaudio.mkv",
            "title": "Multi Audio",
            "sort_title": "multi audio",
            "kind": "movie",
            "library": "Movies",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": 10,
            "duration_seconds": 300.0,
            "audio_tracks": [
                {"index": 0, "codec": "ac3", "language": "eng", "label": "ENG · AC3 · 6ch"},
                {"index": 1, "codec": "ac3", "language": "pol", "label": "POL · AC3 · 6ch"},
            ],
            "source": "scan",
        },
    )
    conn.execute("UPDATE media SET playback_optimized_at = ? WHERE id = ?", (app_module.utcnow(), media_id))
    conn.commit()
    monkeypatch.setattr(
        app_module.hls,
        "manifest_ready",
        lambda media_id_arg, audio_track, *_args, **_kwargs: media_id_arg == media_id and audio_track == 0,
    )

    rows = app_module.playback_conversion_candidate_rows(conn)

    assert [row["id"] for row in rows] == [media_id]
    conn.close()
