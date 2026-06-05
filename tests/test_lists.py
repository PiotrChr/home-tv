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
        memberships = client.get(f"/api/lists/memberships?item_type=media&media_id={movie_id}").json()["items"]
        assert memberships[0]["list_id"] == watching_id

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
        assert dashboard["stats"]["storage"]["movie"] == 10
        assert dashboard["stats"]["storage"]["tv"] == 10
        assert dashboard["stats"]["storage"]["music"] == 10
        watching = next(item for item in dashboard["lists"] if item["id"] == watching_id)
        listening = next(item for item in dashboard["lists"] if item["id"] == listening_id)
        weekend = next(item for item in dashboard["lists"] if item["name"] == "Weekend")

        assert watching["item_count"] == 1
        assert watching["items"][0]["media"]["title"] == "Example Movie"
        assert listening["items"][0]["media"]["title"] == "Example Track"
        assert weekend["items"][0]["series"]["show_title"] == "Example Show"
        assert weekend["items"][0]["series"]["episode_count"] == 1

        remove = client.delete(f"/api/lists/{watching_id}/items/{memberships[0]['item_id']}")
        assert remove.status_code == 200
        removed = remove.json()
        assert removed["list"]["name"] == "Watching"
        assert removed["item"]["media"]["title"] == "Example Movie"
        memberships = client.get(f"/api/lists/memberships?item_type=media&media_id={movie_id}").json()["items"]
        assert memberships == []

        delete_default = client.delete(f"/api/lists/{watching_id}")
        assert delete_default.status_code == 400
        assert delete_default.json()["detail"] == "Default lists cannot be deleted"

        delete_custom = client.delete(f"/api/lists/{custom['id']}")
        assert delete_custom.status_code == 200
        lists_after_delete = client.get("/api/lists").json()["items"]
        assert [item["name"] for item in lists_after_delete] == ["Watching", "Listening"]

        notifications = client.get("/api/notifications").json()
        titles = [item["title"] for item in notifications["items"]]
        assert any(title.startswith("Added to Watching") for title in titles)
        assert any(title.startswith("Removed from Watching") for title in titles)
        assert any(title.startswith("Deleted Weekend") for title in titles)
        assert notifications["unread_count"] >= 2

        sidebar = client.get("/api/sidebar").json()["counts"]
        assert sidebar["lists"] == 2
        assert sidebar["notifications"] == notifications["unread_count"]
    finally:
        app_module.app.dependency_overrides.clear()
        conn.close()
