import sqlite3

from fastapi.testclient import TestClient

from hometv import app as app_module
from hometv.database import SCHEMA
from hometv.media import upsert_media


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
