import sqlite3

from fastapi.testclient import TestClient

from hometv import app as app_module
from hometv.database import SCHEMA
from hometv.media import upsert_media


def test_user_lists_default_and_dashboard_previews() -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    movie_id = upsert_media(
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
    track_id = upsert_media(
        conn,
        {
            "path": "/music/example.mp3",
            "title": "Example Track",
            "sort_title": "example track",
            "kind": "music",
            "library": "Music",
            "container": "mp3",
            "mime_type": "audio/mpeg",
            "size_bytes": 10,
            "artist": "Example Artist",
            "album": "Example Album",
            "source": "scan",
        },
    )
    upsert_media(
        conn,
        {
            "path": "/tv/example.s01e01.mkv",
            "title": "Example Show S01E01",
            "sort_title": "example show s01e01",
            "kind": "tv",
            "library": "TV",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": 10,
            "show_title": "Example Show",
            "season_number": 1,
            "episode_number": 1,
            "episode_title": "Pilot",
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
            json={"username": "listuser", "password": "correct horse battery staple"},
        )
        assert register.status_code == 200

        lists = client.get("/api/lists").json()["items"]
        assert [item["name"] for item in lists[:2]] == ["Watching", "Listening"]
        watching_id = next(item["id"] for item in lists if item["kind"] == "watching")
        listening_id = next(item["id"] for item in lists if item["kind"] == "listening")

        first_add = client.post(
            f"/api/lists/{watching_id}/items",
            json={"item_type": "media", "media_id": movie_id},
        )
        assert first_add.status_code == 200
        second_add = client.post(
            f"/api/lists/{watching_id}/items",
            json={"item_type": "media", "media_id": movie_id},
        )
        assert second_add.status_code == 200

        track_add = client.post(
            f"/api/lists/{listening_id}/items",
            json={"item_type": "media", "media_id": track_id},
        )
        assert track_add.status_code == 200

        custom = client.post("/api/lists", json={"name": "Weekend", "kind": "custom"}).json()
        series_add = client.post(
            f"/api/lists/{custom['id']}/items",
            json={"item_type": "series", "show_title": "Example Show"},
        )
        assert series_add.status_code == 200

        dashboard = client.get("/api/dashboard").json()
        watching = next(item for item in dashboard["lists"] if item["id"] == watching_id)
        listening = next(item for item in dashboard["lists"] if item["id"] == listening_id)
        weekend = next(item for item in dashboard["lists"] if item["name"] == "Weekend")

        assert watching["item_count"] == 1
        assert watching["items"][0]["media"]["title"] == "Example Movie"
        assert listening["items"][0]["media"]["title"] == "Example Track"
        assert weekend["items"][0]["series"]["show_title"] == "Example Show"
        assert weekend["items"][0]["series"]["episode_count"] == 1
    finally:
        app_module.app.dependency_overrides.clear()
        conn.close()
