import sqlite3

from fastapi.testclient import TestClient

from hometv import app as app_module
from hometv.database import SCHEMA
from hometv.media import upsert_media


def test_admin_only_routes_reject_regular_users() -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)

    def override_db():
        yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        client = TestClient(app_module.app)
        owner = client.post("/api/auth/register", json={"username": "owner", "password": "correct horse battery staple"})
        assert owner.status_code == 200
        assert owner.json()["role"] == "admin"

        regular = client.post("/api/auth/register", json={"username": "regular", "password": "correct horse battery staple"})
        assert regular.status_code == 200
        assert regular.json()["role"] == "user"

        assert client.get("/api/downloads").status_code == 403
        assert client.post("/api/libraries/scan").status_code == 403
        assert client.get("/api/admin/metrics").status_code == 403
        assert client.get("/api/admin/movie-requests").status_code == 403

        login_owner = client.post("/api/auth/login", json={"username": "owner", "password": "correct horse battery staple"})
        assert login_owner.status_code == 200
        assert client.get("/api/downloads").status_code == 200
        metrics = client.get("/api/admin/metrics")
        assert metrics.status_code == 200
        assert metrics.json()["users"]["total"] == 2
    finally:
        app_module.app.dependency_overrides.clear()
        conn.close()


def test_scan_response_includes_new_movie_count(monkeypatch) -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)

    class FakeScanner:
        def scan(self, scan_conn):
            upsert_media(
                scan_conn,
                {
                    "path": "/movies/new-arrival.mkv",
                    "title": "New Arrival",
                    "sort_title": "new arrival",
                    "kind": "movie",
                    "library": "Movies",
                    "container": "mkv",
                    "mime_type": "video/x-matroska",
                    "size_bytes": 10,
                    "source": "scan",
                },
            )
            return {"media": 1, "subtitles": 0, "pruned": 0, "repairs": 0, "episode_titles": 0, "duplicates": 0}

    def override_db():
        yield conn

    monkeypatch.setattr(app_module, "scanner", FakeScanner())
    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        client = TestClient(app_module.app)
        register = client.post("/api/auth/register", json={"username": "owner", "password": "correct horse battery staple"})
        assert register.status_code == 200
        body = client.post("/api/libraries/scan").json()
        assert body["media"] == 1
        assert body["new_movies"] == 1
    finally:
        app_module.app.dependency_overrides.clear()
        conn.close()


def test_admin_metrics_include_catalog_and_activity_counts() -> None:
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
            "size_bytes": 1024,
            "source": "scan",
        },
    )
    conn.execute(
        "INSERT INTO subtitles (media_id, path, language, label, format, source, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (movie_id, "/subs/example.srt", "en", "English", "srt", "local", "2026-01-01T00:00:00+00:00"),
    )
    conn.commit()

    def override_db():
        yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        client = TestClient(app_module.app)
        register = client.post("/api/auth/register", json={"username": "owner", "password": "correct horse battery staple"})
        assert register.status_code == 200

        body = client.get("/api/admin/metrics").json()
        assert body["media"]["total"] == 1
        assert body["media"]["storage_bytes"] == 1024
        assert body["media"]["subtitles"] == 1
        assert body["media"]["by_kind"][0]["name"] == "movie"
        assert body["media"]["by_library"][0]["name"] == "Movies"
        assert body["playback"]["active_sessions"] == 0
    finally:
        app_module.app.dependency_overrides.clear()
        conn.close()


def test_configured_admin_usernames_are_promoted() -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    original_admin_users = app_module.settings.admin_users
    object.__setattr__(app_module.settings, "admin_users", "namedadmin")

    def override_db():
        yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        client = TestClient(app_module.app)
        owner = client.post("/api/auth/register", json={"username": "owner", "password": "correct horse battery staple"})
        assert owner.status_code == 200

        named = client.post("/api/auth/register", json={"username": "namedadmin", "password": "correct horse battery staple"})
        assert named.status_code == 200
        assert named.json()["role"] == "admin"
    finally:
        object.__setattr__(app_module.settings, "admin_users", original_admin_users)
        app_module.app.dependency_overrides.clear()
        conn.close()
