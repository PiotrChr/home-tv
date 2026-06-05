import sqlite3

from fastapi.testclient import TestClient

from hometv import app as app_module
from hometv.database import SCHEMA
from hometv.media import upsert_media


def test_local_search_prioritizes_title_relevance() -> None:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    upsert_media(
        conn,
        {
            "path": "/movies/steven-matrix.mkv",
            "title": "Steven Matrix",
            "sort_title": "steven matrix",
            "kind": "movie",
            "library": "Movies",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": 10,
            "source": "scan",
        },
    )
    upsert_media(
        conn,
        {
            "path": "/movies/the-matrix.mkv",
            "title": "The Matrix",
            "sort_title": "matrix",
            "kind": "movie",
            "library": "Movies",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": 10,
            "source": "scan",
        },
    )
    upsert_media(
        conn,
        {
            "path": "/movies/matrix-reloaded.mkv",
            "title": "Matrix Reloaded",
            "sort_title": "matrix reloaded",
            "kind": "movie",
            "library": "Movies",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": 10,
            "source": "scan",
        },
    )
    conn.commit()

    try:
        titles = [item["title"] for item in app_module.local_search_results(conn, "Matrix", 10)]
        assert titles[:3] == ["The Matrix", "Matrix Reloaded", "Steven Matrix"]
    finally:
        conn.close()


def test_global_search_returns_local_and_remote_results(monkeypatch) -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    upsert_media(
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
    upsert_media(
        conn,
        {
            "path": "/downloads/example-download.mp4",
            "title": "Example Download",
            "sort_title": "example download",
            "kind": "video",
            "library": "Downloads",
            "container": "mp4",
            "mime_type": "video/mp4",
            "size_bytes": 10,
            "source": "scan",
        },
    )
    upsert_media(
        conn,
        {
            "path": "/tv/example.s01e01.mkv",
            "title": "Example Pilot",
            "sort_title": "example show 01 001 example pilot",
            "kind": "tv",
            "library": "TV",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": 10,
            "show_title": "Example Show",
            "season_number": 1,
            "episode_number": 1,
            "episode_title": "Example Pilot",
            "source": "scan",
        },
    )
    upsert_media(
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
    conn.commit()

    async def fake_remote_search(settings, query, limit):
        return [
            {
                "scope": "remote",
                "provider": "Fake",
                "type": "movie",
                "kind": "movie",
                "title": f"{query} Remote",
                "subtitle": "Movie · 2024",
                "external_url": "https://example.test/movie",
            }
        ]

    def override_db():
        yield conn

    monkeypatch.setattr(app_module, "remote_search_results", fake_remote_search)
    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        client = TestClient(app_module.app)
        register = client.post(
            "/api/auth/register",
            json={"username": "searchuser", "password": "correct horse battery staple"},
        )
        assert register.status_code == 200

        body = client.get("/api/search?q=Example&limit=10").json()
        local_titles = {item["title"] for item in body["local"]}
        assert "Example Movie" in local_titles
        assert "Example Download" in local_titles
        assert "Example Show" in local_titles
        assert "Example Album" in local_titles
        assert body["remote"][0]["title"] == "Example Remote"
    finally:
        app_module.app.dependency_overrides.clear()
        conn.close()
