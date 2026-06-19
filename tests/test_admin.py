import sqlite3

from fastapi.testclient import TestClient

from hometv import app as app_module
from hometv.config import Settings
from hometv.database import SCHEMA, connect, init_db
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


def test_library_scan_result_includes_new_movie_count(monkeypatch) -> None:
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

    monkeypatch.setattr(app_module, "scanner", FakeScanner())
    try:
        body = app_module.run_library_scan(conn)
        assert body["media"] == 1
        assert body["new_movies"] == 1
    finally:
        conn.close()


def test_scan_endpoint_rejects_concurrent_scan() -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)

    def override_db():
        yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    with app_module.SCAN_JOB_LOCK:
        app_module.SCAN_JOBS.clear()
        app_module.SCAN_JOBS["active"] = {
            "id": "active",
            "status": "running",
            "step": "cataloging",
            "detail": "Cataloging media",
            "current": 3,
            "total": 10,
            "created_at": app_module.utcnow(),
            "updated_at": app_module.utcnow(),
            "result": None,
            "error": None,
        }
    try:
        client = TestClient(app_module.app)
        register = client.post("/api/auth/register", json={"username": "owner", "password": "correct horse battery staple"})
        assert register.status_code == 200
        response = client.post("/api/libraries/scan")
        assert response.status_code == 409
        assert response.json()["detail"]["job_id"] == "active"
    finally:
        with app_module.SCAN_JOB_LOCK:
            app_module.SCAN_JOBS.clear()
        app_module.app.dependency_overrides.clear()
        conn.close()


def test_scan_job_publishes_staged_catalog(tmp_path, monkeypatch) -> None:
    test_settings = Settings(
        data_dir=tmp_path / "data",
        movies_dir=tmp_path / "movies",
        tv_dir=tmp_path / "tv",
        music_dir=tmp_path / "music",
        downloads_dir=tmp_path / "downloads",
        subtitles_dir=tmp_path / "subtitles",
    )
    init_db(test_settings)

    class FakeScanner:
        def scan(self, scan_conn, progress=None, commit=True):
            upsert_media(
                scan_conn,
                {
                    "path": "/movies/background-arrival.mkv",
                    "title": "Background Arrival",
                    "sort_title": "background arrival",
                    "kind": "movie",
                    "library": "Movies",
                    "container": "mkv",
                    "mime_type": "video/x-matroska",
                    "size_bytes": 10,
                    "source": "scan",
                },
            )
            if commit:
                scan_conn.commit()
            if progress:
                progress("cataloged", "Catalog scan complete", 1, 1)
            return {"media": 1, "subtitles": 0, "pruned": 0, "repairs": 0, "episode_titles": 0, "duplicates": 0}

    monkeypatch.setattr(app_module, "settings", test_settings)
    monkeypatch.setattr(app_module, "scanner", FakeScanner())
    with app_module.SCAN_JOB_LOCK:
        app_module.SCAN_JOBS.clear()
        app_module.SCAN_JOBS["job"] = {
            "id": "job",
            "status": "queued",
            "step": "queued",
            "detail": "Queued library scan",
            "current": None,
            "total": None,
            "created_at": app_module.utcnow(),
            "updated_at": app_module.utcnow(),
            "result": None,
            "error": None,
        }
    try:
        app_module.run_scan_job("job")
        with connect(test_settings.db_path) as conn:
            media = conn.execute("SELECT * FROM media WHERE path = ?", ("/movies/background-arrival.mkv",)).fetchone()
        assert media["title"] == "Background Arrival"
        assert app_module.SCAN_JOBS["job"]["status"] == "complete"
    finally:
        with app_module.SCAN_JOB_LOCK:
            app_module.SCAN_JOBS.clear()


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
    upsert_media(
        conn,
        {
            "path": "/downloads/example-download.mkv",
            "title": "Example Download",
            "sort_title": "example download",
            "kind": "video",
            "library": "Downloads",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": 2048,
            "source": "scan",
        },
    )
    upsert_media(
        conn,
        {
            "path": "/tv/example-show/s01e01.mkv",
            "title": "Pilot",
            "sort_title": "example show 01 001 pilot",
            "kind": "tv",
            "library": "TV",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": 4096,
            "show_title": "Example Show",
            "season_number": 1,
            "episode_number": 1,
            "episode_title": "Pilot",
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
        assert body["media"]["total"] == 3
        assert body["media"]["storage_bytes"] == 7168
        assert body["media"]["subtitles"] == 1
        assert body["media"]["by_kind"][0]["name"] == "movie"
        assert body["media"]["by_kind"][0]["count"] == 2
        assert body["media"]["by_kind"][1]["name"] == "series"
        libraries = {row["name"] for row in body["media"]["by_library"]}
        assert {"Movies", "Downloads", "TV"} <= libraries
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
