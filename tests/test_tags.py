import sqlite3

from fastapi.testclient import TestClient

from hometv import app as app_module
from hometv.database import SCHEMA
from hometv.media import mark_duplicate_media, upsert_media


def test_media_genre_tag_edit_and_backfill() -> None:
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
            "genres": ["Drama", "Crime"],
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
            json={"username": "taguser", "password": "correct horse battery staple"},
        )
        assert register.status_code == 200

        backfill = client.post("/api/media/tags/backfill")
        assert backfill.status_code == 200
        assert backfill.json()["updated"] == 1
        movie = client.get(f"/api/media/{movie_id}").json()
        assert movie["tags"] == ["Drama", "Crime"]

        updated = client.patch(
            f"/api/media/{movie_id}/tags",
            json={"genres": ["Drama", "Mystery"], "tags": ["Slow burn", "Silent"]},
        )
        assert updated.status_code == 200
        body = updated.json()
        assert body["genres"] == ["Drama", "Mystery"]
        assert body["tags"] == ["Slow burn", "Silent"]

        filtered = client.get("/api/media?tag=Silent").json()["items"]
        assert [item["id"] for item in filtered] == [movie_id]
        catalog = client.get("/api/catalog").json()
        assert {"name": "Silent", "count": 1} in catalog["tags"]
    finally:
        app_module.app.dependency_overrides.clear()
        conn.close()


def test_movie_listing_uses_scan_deduplication_for_parts_and_title_variants() -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    merlin_part2 = upsert_media(
        conn,
        {
            "path": "/movies/Merlin.1998.Part2.mkv",
            "title": "Merlin",
            "sort_title": "merlin",
            "kind": "movie",
            "library": "Movies",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": 200,
            "year": 1998,
            "plex_rating_key": 120,
            "source": "plex",
        },
    )
    merlin_part1 = upsert_media(
        conn,
        {
            "path": "/movies/Merlin.1998.Part1.mkv",
            "title": "Merlin",
            "sort_title": "merlin",
            "kind": "movie",
            "library": "Movies",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": 190,
            "year": 1998,
            "plex_rating_key": 120,
            "source": "plex",
        },
    )
    small_hateful = upsert_media(
        conn,
        {
            "path": "/downloads/The.Hateful.Eight.2015.1080p.mp4",
            "title": "The Hateful Eight",
            "sort_title": "hateful eight",
            "kind": "video",
            "library": "Downloads",
            "container": "mp4",
            "mime_type": "video/mp4",
            "size_bytes": 100,
            "year": 2015,
            "source": "scan",
        },
    )
    large_hateful = upsert_media(
        conn,
        {
            "path": "/downloads/The.Hateful.Eight.2015.2160p.mkv",
            "title": "The Hateful Eight",
            "sort_title": "hateful eight",
            "kind": "video",
            "library": "Downloads",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": 1000,
            "year": 2015,
            "source": "scan",
        },
    )
    assert mark_duplicate_media(conn) == 2
    conn.commit()

    def override_db():
        yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        client = TestClient(app_module.app)
        register = client.post(
            "/api/auth/register",
            json={"username": "dedupeuser", "password": "correct horse battery staple"},
        )
        assert register.status_code == 200

        body = client.get("/api/media?kind=movie&limit=20").json()
        ids = {item["title"]: item["id"] for item in body["items"]}
        assert body["total"] == 2
        assert ids["Merlin"] == merlin_part1
        assert ids["The Hateful Eight"] == large_hateful
        assert merlin_part2 not in ids.values()
        assert small_hateful not in ids.values()

        catalog = client.get("/api/catalog").json()
        assert catalog["total"] == 2
    finally:
        app_module.app.dependency_overrides.clear()
        conn.close()
