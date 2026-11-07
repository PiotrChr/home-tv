import sqlite3

from fastapi.testclient import TestClient

from hometv import app as app_module
from hometv.config import Settings
from hometv.database import SCHEMA, connect, init_db
from hometv.media import mark_duplicate_media, upsert_media
from hometv.transcode import HlsManager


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

        regular = client.post("/api/auth/register", json={"username": "regular", "password": "correct horse battery staple", "invitation_token": client.post("/api/admin/invitations", json={}).json()["token"]})
        assert regular.status_code == 200
        assert regular.json()["role"] == "user"

        assert client.get("/api/downloads").status_code == 403
        assert client.post("/api/admin/metadata-cleanup").status_code == 403
        assert client.post("/api/admin/metadata-cleanup/media/1").status_code == 403
        assert client.post("/api/admin/metadata-cleanup/batch", json={"media_ids": [1]}).status_code == 403
        assert client.get("/api/admin/catalog").status_code == 403
        assert client.get("/api/admin/catalog/search", params={"q": "matrix"}).status_code == 403
        assert client.get("/api/admin/metrics").status_code == 403
        assert client.get("/api/admin/health").status_code == 403
        assert client.get("/api/admin/events").status_code == 403
        assert client.get("/api/admin/events/dates").status_code == 403
        assert client.get("/api/admin/feedback").status_code == 403
        assert client.get("/api/admin/movie-requests").status_code == 403

        login_owner = client.post("/api/auth/login", json={"username": "owner", "password": "correct horse battery staple"})
        assert login_owner.status_code == 200
        assert client.get("/api/downloads").status_code == 200
        metrics = client.get("/api/admin/metrics")
        assert metrics.status_code == 200
        assert metrics.json()["users"]["total"] == 2
        health = client.get("/api/admin/health")
        assert health.status_code == 200
        health_body = health.json()
        assert health_body["overall_status"] in {"healthy", "warning", "error"}
        assert {section["id"] for section in health_body["sections"]} == {
            "backend",
            "workers",
            "search",
            "subtitles",
            "setup",
        }
        search_checks = {
            item["name"]: item for section in health_body["sections"] if section["id"] == "search"
            for item in section["items"]
        }
        assert search_checks["TMDb"]["status"] in {"healthy", "disabled"}
        assert "api_key" not in str(health_body).lower()
        assert "read_access_token" not in str(health_body).lower()
    finally:
        app_module.app.dependency_overrides.clear()
        conn.close()


def test_admin_can_list_users_and_reset_a_password() -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)

    def override_db():
        yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        admin = TestClient(app_module.app)
        regular = TestClient(app_module.app)
        assert admin.post(
            "/api/auth/register",
            json={"username": "owner", "password": "correct horse battery staple"},
        ).status_code == 200
        created = regular.post(
            "/api/auth/register",
            json={"username": "regular", "password": "correct horse battery staple", "invitation_token": admin.post("/api/admin/invitations", json={}).json()["token"]},
        )
        assert created.status_code == 200
        regular_id = created.json()["id"]

        assert regular.get("/api/admin/users").status_code == 403
        assert regular.put(
            f"/api/admin/users/{regular_id}/password",
            json={"password": "new password value"},
        ).status_code == 403

        users = admin.get("/api/admin/users")
        assert users.status_code == 200
        assert [(item["username"], item["role"]) for item in users.json()["items"]] == [
            ("owner", "admin"),
            ("regular", "user"),
        ]
        assert admin.put(
            f"/api/admin/users/{regular_id}/password",
            json={"password": "short"},
        ).status_code == 422
        assert admin.put(
            "/api/admin/users/999/password",
            json={"password": "new password value"},
        ).status_code == 404

        reset = admin.put(
            f"/api/admin/users/{regular_id}/password",
            json={"password": "new password value"},
        )
        assert reset.status_code == 200
        assert reset.json() == {
            "status": "ok",
            "user": {"id": regular_id, "username": "regular", "role": "user"},
        }
        assert TestClient(app_module.app).post(
            "/api/auth/login",
            json={"username": "regular", "password": "correct horse battery staple"},
        ).status_code == 401
        assert TestClient(app_module.app).post(
            "/api/auth/login",
            json={"username": "regular", "password": "new password value"},
        ).status_code == 200
    finally:
        app_module.app.dependency_overrides.clear()
        conn.close()


def test_admin_backend_events_are_listed_and_paginated() -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)

    def override_db():
        yield conn

    with app_module.BACKEND_EVENT_LOCK:
        app_module.BACKEND_EVENTS.clear()
        app_module.BACKEND_EVENT_SEQUENCE = 0

    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        client = TestClient(app_module.app)
        assert client.post("/api/auth/register", json={"username": "owner", "password": "correct horse battery staple"}).status_code == 200

        first = app_module.emit_backend_event("scan", "Scan started", detail="Preparing scan")
        second = app_module.emit_backend_event(
            "playback_conversion",
            "Playback conversion failed",
            level="error",
            detail="ffmpeg exited",
            media_id=44,
            data={"worker": "home-tv-convert"},
        )
        third = app_module.emit_backend_event("scan", "Scan complete", detail="Done")

        listed = client.get("/api/admin/events", params={"limit": 2}).json()
        assert listed["latest_id"] == third["id"]
        assert listed["has_more_older"] is True
        assert [item["message"] for item in listed["items"]] == ["Playback conversion failed", "Scan complete"]
        assert listed["items"][0]["level"] == "error"
        assert listed["items"][0]["media_id"] == 44

        after = client.get("/api/admin/events", params={"after_id": first["id"]}).json()
        assert [item["id"] for item in after["items"]] == [second["id"], third["id"]]

        before = client.get("/api/admin/events", params={"limit": 1, "before_id": third["id"]}).json()
        assert [item["id"] for item in before["items"]] == [second["id"]]
    finally:
        with app_module.BACKEND_EVENT_LOCK:
            app_module.BACKEND_EVENTS.clear()
            app_module.BACKEND_EVENT_SEQUENCE = 0
        app_module.app.dependency_overrides.clear()
        conn.close()


def test_admin_backend_events_are_persisted_and_loaded_by_date(tmp_path, monkeypatch) -> None:
    test_settings = Settings(data_dir=tmp_path / "data", secret_key="test-secret")
    test_settings.ensure_dirs()
    monkeypatch.setattr(app_module, "settings", test_settings)
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)

    def override_db():
        yield conn

    with app_module.BACKEND_EVENT_LOCK:
        app_module.BACKEND_EVENTS.clear()
        app_module.BACKEND_EVENT_SEQUENCE = 0

    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        client = TestClient(app_module.app)
        assert client.post("/api/auth/register", json={"username": "owner", "password": "correct horse battery staple"}).status_code == 200

        event = app_module.emit_backend_event("scan", "Persisted scan event", detail="Written to JSONL")
        event_date = app_module.backend_event_date_from_timestamp(event["created_at"])
        assert (test_settings.backend_event_dir / f"backend-events-{event_date}.jsonl").exists()

        with app_module.BACKEND_EVENT_LOCK:
            app_module.BACKEND_EVENTS.clear()
            app_module.BACKEND_EVENT_SEQUENCE = 0

        dates = client.get("/api/admin/events/dates").json()
        assert dates["latest_date"] == event_date
        assert event_date in dates["dates"]

        listed = client.get("/api/admin/events", params={"date": event_date}).json()
        assert listed["date"] == event_date
        assert listed["total"] == 1
        assert listed["truncated"] is False
        assert [item["message"] for item in listed["items"]] == ["Persisted scan event"]

        app_module.initialize_backend_events_from_disk()
        assert app_module.latest_backend_event_id() == event["id"]
        assert [item["message"] for item in app_module.backend_event_rows(limit=10)] == ["Persisted scan event"]
    finally:
        with app_module.BACKEND_EVENT_LOCK:
            app_module.BACKEND_EVENTS.clear()
            app_module.BACKEND_EVENT_SEQUENCE = 0
        app_module.app.dependency_overrides.clear()
        conn.close()


def test_scan_progress_events_are_milestone_based() -> None:
    with app_module.BACKEND_EVENT_LOCK:
        app_module.BACKEND_EVENTS.clear()
        app_module.BACKEND_EVENT_SEQUENCE = 0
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
        progress = app_module.scan_job_progress("job")
        progress("publishing", "Publishing media catalog", 100, 1000)
        progress("publishing", "Publishing media catalog", 200, 1000)
        progress("publishing", "Publishing media catalog", 300, 1000)
        progress("publishing", "Publishing subtitles", 400, 1000)

        assert [event["message"] for event in app_module.backend_event_rows(limit=10)] == [
            "Publishing media catalog",
            "Publishing subtitles",
        ]
    finally:
        with app_module.SCAN_JOB_LOCK:
            app_module.SCAN_JOBS.clear()
        with app_module.BACKEND_EVENT_LOCK:
            app_module.BACKEND_EVENTS.clear()
            app_module.BACKEND_EVENT_SEQUENCE = 0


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
    monkeypatch.setattr(
        app_module,
        "run_ai_label_cleanup",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("scan should not run AI cleanup")),
    )
    try:
        body = app_module.run_library_scan(conn)
        assert body["media"] == 1
        assert body["new_movies"] == 1
    finally:
        conn.close()


def test_scan_endpoint_allows_regular_users(monkeypatch) -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)

    def override_db():
        yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    monkeypatch.setattr(app_module, "start_scan_job", lambda **_kwargs: {"status": "running", "job_id": "scan"})
    try:
        client = TestClient(app_module.app)
        owner = client.post("/api/auth/register", json={"username": "owner", "password": "correct horse battery staple"})
        assert owner.status_code == 200
        regular = client.post("/api/auth/register", json={"username": "regular", "password": "correct horse battery staple", "invitation_token": client.post("/api/admin/invitations", json={}).json()["token"]})
        assert regular.status_code == 200

        response = client.post("/api/libraries/scan")

        assert response.status_code == 200
        assert response.json()["job_id"] == "scan"
    finally:
        app_module.app.dependency_overrides.clear()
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


def test_metadata_cleanup_endpoint_rejects_concurrent_cleanup() -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)

    def override_db():
        yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    with app_module.METADATA_CLEANUP_JOB_LOCK:
        app_module.METADATA_CLEANUP_JOBS.clear()
        app_module.METADATA_CLEANUP_JOBS["active"] = {
            "id": "active",
            "status": "running",
            "step": "ai_labels",
            "detail": "Cleaning metadata",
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
        response = client.post("/api/admin/metadata-cleanup")
        assert response.status_code == 409
        assert response.json()["detail"]["job_id"] == "active"
    finally:
        with app_module.METADATA_CLEANUP_JOB_LOCK:
            app_module.METADATA_CLEANUP_JOBS.clear()
        app_module.app.dependency_overrides.clear()
        conn.close()


def test_metadata_cleanup_job_processes_all_rows_and_returns_log(tmp_path, monkeypatch) -> None:
    test_settings = Settings(
        data_dir=tmp_path / "data",
        movies_dir=tmp_path / "movies",
        tv_dir=tmp_path / "tv",
        music_dir=tmp_path / "music",
        downloads_dir=tmp_path / "downloads",
        subtitles_dir=tmp_path / "subtitles",
        ai_api_url="https://ai.example.test",
        ai_api_key="test-key",
        ai_api_model="test-model",
    )
    init_db(test_settings)
    with connect(test_settings.db_path) as conn:
        media_id = upsert_media(
            conn,
            {
                "path": "/music/Dire Straits/Dire Straits-The Studio Albums 1978-1991-(00602508391361)-REMASTERED LIMITED EDITION BOXSET-6CD-FLAC-2020-WRE/01.flac",
                "title": "Down To The Waterline",
                "sort_title": "down to the waterline",
                "kind": "music",
                "library": "Music",
                "container": "flac",
                "mime_type": "audio/flac",
                "size_bytes": 10,
                "artist": "Dire Straits",
                "album": "Dire Straits-The Studio Albums 1978-1991-(00602508391361)-REMASTERED LIMITED EDITION BOXSET-6CD-FLAC-2020-WRE",
                "track": 1,
                "year": 2020,
                "source": "scan",
            },
        )
        conn.execute(
            "UPDATE media SET label_dirty = 0, label_cleaned_at = ? WHERE id = ?",
            ("2026-01-01T00:00:00+00:00", media_id),
        )

    def fake_label_batch(items):
        assert [item["id"] for item in items] == [media_id]
        assert "REMASTERED LIMITED EDITION" in items[0]["album"]
        return {
            "items": [
                {
                    "id": media_id,
                    "status": "clean",
                    "confidence": 0.98,
                    "artist": "Dire Straits",
                    "album": "The Studio Albums 1978-1991",
                    "title": "Down to the Waterline",
                    "track": 1,
                    "year": 2020,
                }
            ]
        }

    monkeypatch.setattr(app_module, "settings", test_settings)
    monkeypatch.setattr(app_module, "request_ai_label_batch", fake_label_batch)
    monkeypatch.setattr(app_module, "fetch_remote_art_for_clean_item", lambda _conn, _item: False)
    with app_module.METADATA_CLEANUP_JOB_LOCK:
        app_module.METADATA_CLEANUP_JOBS.clear()
        app_module.METADATA_CLEANUP_JOBS["job"] = {
            "id": "job",
            "status": "queued",
            "step": "queued",
            "detail": "Queued metadata cleanup",
            "current": None,
            "total": None,
            "created_at": app_module.utcnow(),
            "updated_at": app_module.utcnow(),
            "result": None,
            "error": None,
        }
    try:
        app_module.run_metadata_cleanup_job("job")
        job = app_module.METADATA_CLEANUP_JOBS["job"]
        assert job["status"] == "complete"
        assert job["result"]["ai_label_total"] == 1
        assert job["result"]["ai_label_changes"] == 1
        assert job["log"][0]["status"] == "updated"
        assert job["result"]["ai_label_log"][0]["status"] == "updated"
        with connect(test_settings.db_path) as conn:
            row = conn.execute("SELECT * FROM media WHERE id = ?", (media_id,)).fetchone()
        assert row["album"] == "The Studio Albums 1978-1991"
        assert row["title"] == "Down to the Waterline"
        assert row["label_dirty"] == 0
    finally:
        with app_module.METADATA_CLEANUP_JOB_LOCK:
            app_module.METADATA_CLEANUP_JOBS.clear()


def test_metadata_cleanup_job_records_detailed_batch_errors(tmp_path, monkeypatch) -> None:
    test_settings = Settings(
        data_dir=tmp_path / "data",
        movies_dir=tmp_path / "movies",
        tv_dir=tmp_path / "tv",
        music_dir=tmp_path / "music",
        downloads_dir=tmp_path / "downloads",
        subtitles_dir=tmp_path / "subtitles",
        ai_api_url="https://ai.example.test",
        ai_api_key="test-key",
        ai_api_model="test-model",
    )
    init_db(test_settings)
    with connect(test_settings.db_path) as conn:
        media_id = upsert_media(
            conn,
            {
                "path": "/movies/noisy-release.2024.1080p.mkv",
                "title": "Noisy Release 2024 1080p",
                "sort_title": "noisy release 2024 1080p",
                "kind": "movie",
                "library": "Movies",
                "container": "mkv",
                "mime_type": "video/x-matroska",
                "size_bytes": 10,
                "year": 2024,
                "source": "scan",
            },
        )

    def fake_label_batch(_items):
        raise RuntimeError("AI provider returned invalid JSON")

    monkeypatch.setattr(app_module, "settings", test_settings)
    monkeypatch.setattr(app_module, "request_ai_label_batch", fake_label_batch)
    with app_module.METADATA_CLEANUP_JOB_LOCK:
        app_module.METADATA_CLEANUP_JOBS.clear()
        app_module.METADATA_CLEANUP_JOBS["job"] = {
            "id": "job",
            "status": "queued",
            "step": "queued",
            "detail": "Queued metadata cleanup",
            "current": None,
            "total": None,
            "created_at": app_module.utcnow(),
            "updated_at": app_module.utcnow(),
            "result": None,
            "error": None,
            "log": [],
            "summary": None,
        }
    try:
        app_module.run_metadata_cleanup_job("job")
        job = app_module.METADATA_CLEANUP_JOBS["job"]
        assert job["status"] == "complete"
        assert job["summary"]["ai_label_errors"] == 1
        assert job["result"]["ai_label_errors"] == 1
        assert job["log"][0]["status"] == "error"
        assert job["log"][0]["error_type"] == "RuntimeError"
        assert "invalid JSON" in job["log"][0]["message"]
        assert job["log"][0]["ids"] == [media_id]
        assert job["log"][0]["samples"][0]["id"] == media_id
    finally:
        with app_module.METADATA_CLEANUP_JOB_LOCK:
            app_module.METADATA_CLEANUP_JOBS.clear()


def test_metadata_cleanup_media_endpoint_can_preview_and_apply(tmp_path, monkeypatch) -> None:
    test_settings = Settings(
        data_dir=tmp_path / "data",
        movies_dir=tmp_path / "movies",
        tv_dir=tmp_path / "tv",
        music_dir=tmp_path / "music",
        downloads_dir=tmp_path / "downloads",
        subtitles_dir=tmp_path / "subtitles",
        ai_api_url="https://ai.example.test",
        ai_api_key="test-key",
        ai_api_model="test-model",
    )
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    media_id = upsert_media(
        conn,
        {
            "path": "/movies/2001.A.Space.Odyssey.1968.1080p.BluRay.x264-[YTS.AM].mkv",
            "title": "2001.A.Space.Odyssey.1968.1080p.BluRay.x264-[YTS.AM]",
            "sort_title": "2001 a space odyssey 1968 1080p bluray x264 yts am",
            "kind": "movie",
            "library": "Movies",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": 10,
            "year": 1968,
            "source": "scan",
        },
    )
    conn.commit()

    def override_db():
        yield conn

    def fake_label_batch(items):
        assert [item["id"] for item in items] == [media_id]
        assert "YTS.AM" in items[0]["title"]
        return {
            "items": [
                {
                    "id": media_id,
                    "status": "clean",
                    "confidence": 0.99,
                    "title": "2001: A Space Odyssey",
                    "year": 1968,
                }
            ]
        }

    monkeypatch.setattr(app_module, "settings", test_settings)
    monkeypatch.setattr(app_module, "request_ai_label_batch", fake_label_batch)
    monkeypatch.setattr(app_module, "fetch_remote_art_for_clean_item", lambda _conn, _item: False)
    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        client = TestClient(app_module.app)
        assert client.post(
            "/api/auth/register",
            json={"username": "owner", "password": "correct horse battery staple"},
        ).status_code == 200

        preview = client.post(f"/api/admin/metadata-cleanup/media/{media_id}")
        assert preview.status_code == 200
        preview_body = preview.json()
        assert preview_body["apply"] is False
        assert preview_body["elapsed_ms"] >= 0
        assert preview_body["summary"]["ai_label_suggestions"] == 1
        assert preview_body["log"][0]["status"] == "suggested"
        assert preview_body["log"][0]["suggested"]["title"] == "2001: A Space Odyssey"
        assert preview_body["ai_payload"]["items"][0]["title"] == "2001: A Space Odyssey"
        row = conn.execute("SELECT title FROM media WHERE id = ?", (media_id,)).fetchone()
        assert row["title"].startswith("2001.A.Space.Odyssey")

        applied = client.post(f"/api/admin/metadata-cleanup/media/{media_id}?apply=true")
        assert applied.status_code == 200
        applied_body = applied.json()
        assert applied_body["apply"] is True
        assert applied_body["summary"]["ai_labels"] == 1
        assert applied_body["summary"]["ai_label_changes"] == 1
        assert applied_body["items"][0]["title"] == "2001: A Space Odyssey"
        row = conn.execute("SELECT title, label_dirty FROM media WHERE id = ?", (media_id,)).fetchone()
        assert row["title"] == "2001: A Space Odyssey"
        assert row["label_dirty"] == 0
    finally:
        app_module.app.dependency_overrides.clear()
        conn.close()


def test_metadata_cleanup_batch_endpoint_reports_missing_ids_and_errors(tmp_path, monkeypatch) -> None:
    test_settings = Settings(
        data_dir=tmp_path / "data",
        movies_dir=tmp_path / "movies",
        tv_dir=tmp_path / "tv",
        music_dir=tmp_path / "music",
        downloads_dir=tmp_path / "downloads",
        subtitles_dir=tmp_path / "subtitles",
        ai_api_url="https://ai.example.test",
        ai_api_key="test-key",
        ai_api_model="test-model",
    )
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    media_id = upsert_media(
        conn,
        {
            "path": "/movies/noisy.2024.1080p.mkv",
            "title": "Noisy 2024 1080p",
            "sort_title": "noisy 2024 1080p",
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

    def fake_label_batch(_items):
        raise TimeoutError("provider read timed out")

    monkeypatch.setattr(app_module, "settings", test_settings)
    monkeypatch.setattr(app_module, "request_ai_label_batch", fake_label_batch)
    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        client = TestClient(app_module.app)
        assert client.post(
            "/api/auth/register",
            json={"username": "owner", "password": "correct horse battery staple"},
        ).status_code == 200
        response = client.post("/api/admin/metadata-cleanup/batch", json={"media_ids": [media_id, 9999]})
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "error"
        assert body["error_code"] == "TimeoutError"
        assert "provider read timed out" in body["error_message"]
        assert body["found"] == 1
        assert body["missing_ids"] == [9999]
        assert body["summary"]["ai_label_errors"] == 1
        assert body["log"][0]["error_type"] == "TimeoutError"
        assert body["log"][0]["ids"] == [media_id]
        assert "timed out" in body["log"][0]["message"]
    finally:
        app_module.app.dependency_overrides.clear()
        conn.close()


def test_admin_catalog_json_is_paginated_and_can_return_ai_label_inputs() -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    first_id = upsert_media(
        conn,
        {
            "path": "/movies/first.mkv",
            "title": "First Movie",
            "sort_title": "first movie",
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
            "path": "/music/artist/album/01.flac",
            "title": "Track One",
            "sort_title": "artist album 001 track one",
            "kind": "music",
            "library": "Music",
            "container": "flac",
            "mime_type": "audio/flac",
            "size_bytes": 10,
            "artist": "Artist",
            "album": "Album",
            "track": 1,
            "source": "scan",
        },
    )
    conn.commit()

    def override_db():
        yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        client = TestClient(app_module.app)
        assert client.post(
            "/api/auth/register",
            json={"username": "owner", "password": "correct horse battery staple"},
        ).status_code == 200
        body = client.get("/api/admin/catalog", params={"limit": 1, "offset": 0, "ai_label_input": True}).json()
        assert body["total"] == 2
        assert body["offset"] == 0
        assert body["limit"] == 1
        assert body["next_offset"] == 1
        assert body["items"][0]["media"]["id"] == first_id
        assert body["items"][0]["ai_label_input"]["id"] == first_id

        alias_body = client.get("/api/admin/catalog-json", params={"limit": 10, "kind": "music"}).json()
        assert alias_body["total"] == 1
        assert alias_body["items"][0]["kind"] == "music"

        search_body = client.get("/api/admin/catalog/search", params={"q": "artist", "kind": "music"}).json()
        assert search_body["total"] == 1
        assert search_body["items"][0]["album"] == "Album"
    finally:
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

    class RecordingQueue:
        def put(self, _item):
            return None

    monkeypatch.setattr(app_module, "PLAYBACK_CONVERSION_QUEUE", RecordingQueue())
    monkeypatch.setattr(app_module, "ensure_playback_conversion_workers", lambda: None)
    with app_module.BACKEND_EVENT_LOCK:
        app_module.BACKEND_EVENTS.clear()
        app_module.BACKEND_EVENT_SEQUENCE = 0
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
        assert app_module.SCAN_JOBS["job"]["result"]["playback_conversion_candidates"] == 1
        assert app_module.SCAN_JOBS["job"]["result"]["playback_conversions_queued"] == 1
        assert "Queued HLS packages" in [
            event["message"] for event in app_module.backend_event_rows(limit=20)
        ]
    finally:
        with app_module.SCAN_JOB_LOCK:
            app_module.SCAN_JOBS.clear()
        with app_module.BACKEND_EVENT_LOCK:
            app_module.BACKEND_EVENTS.clear()
            app_module.BACKEND_EVENT_SEQUENCE = 0
        with app_module.PLAYBACK_CONVERSION_JOB_LOCK:
            app_module.PLAYBACK_CONVERSION_JOBS.clear()
            app_module.PLAYBACK_CONVERSION_QUEUE_TOKENS.clear()
            app_module.PLAYBACK_CONVERSION_QUEUE_PRIORITIES.clear()
            app_module.PLAYBACK_CONVERSION_PREEMPTIONS.clear()


def test_library_scan_can_opt_in_to_auto_queue_playback_conversions(tmp_path, monkeypatch) -> None:
    test_settings = Settings(
        data_dir=tmp_path / "data",
        movies_dir=tmp_path / "movies",
        tv_dir=tmp_path / "tv",
        music_dir=tmp_path / "music",
        downloads_dir=tmp_path / "downloads",
        subtitles_dir=tmp_path / "subtitles",
        secret_key="test-secret",
        auto_queue_playback_conversions=True,
    )
    init_db(test_settings)

    class FakeScanner:
        def scan(self, scan_conn):
            media_id = upsert_media(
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
                    "duration_seconds": 120,
                    "audio_tracks": [{"index": 0, "codec": "ac3", "language": "eng"}],
                    "playback_optimization_candidate": 1,
                    "playback_optimization_reason": "MKV container may need browser-safe playback cache",
                    "source": "scan",
                },
            )
            return {"media": 1, "subtitles": 0, "new_movies": 1, "ids": [media_id]}

    monkeypatch.setattr(app_module, "settings", test_settings)
    monkeypatch.setattr(app_module, "scanner", FakeScanner())
    queued_rows = []

    monkeypatch.setattr(
        app_module,
        "queue_playback_conversion_rows",
        lambda rows, **_kwargs: queued_rows.extend(rows) or len(rows),
    )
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
        assert app_module.SCAN_JOBS["job"]["status"] == "complete"
        assert app_module.SCAN_JOBS["job"]["result"]["playback_conversion_candidates"] == 1
        assert app_module.SCAN_JOBS["job"]["result"]["playback_conversions_queued"] == 1
        assert [row["path"] for row in queued_rows] == ["/movies/background-arrival.mkv"]
    finally:
        with app_module.SCAN_JOB_LOCK:
            app_module.SCAN_JOBS.clear()


def test_library_scan_reconciles_published_packages_before_auto_queue(tmp_path, monkeypatch) -> None:
    test_settings = Settings(
        data_dir=tmp_path / "data",
        transcode_root=tmp_path / "transcodes",
        movies_dir=tmp_path / "movies",
        tv_dir=tmp_path / "tv",
        music_dir=tmp_path / "music",
        downloads_dir=tmp_path / "downloads",
        subtitles_dir=tmp_path / "subtitles",
        secret_key="test-secret",
        auto_queue_playback_conversions=True,
    )
    init_db(test_settings)
    version = "v0123456789abcdef"
    with connect(test_settings.db_path) as conn:
        media_id = upsert_media(
            conn,
            {
                "path": "/movies/already-converted.mkv",
                "title": "Already Converted",
                "sort_title": "already converted",
                "year": 2023,
                "kind": "movie",
                "library": "Movies",
                "container": "mkv",
                "mime_type": "video/x-matroska",
                "size_bytes": 100,
                "source_fingerprint": "100:1",
                "audio_tracks": [{"index": 0, "codec": "ac3", "language": "eng"}],
                "hls_status": "ready",
                "hls_version": version,
                "playback_optimized_at": "2026-08-01T12:00:00+00:00",
                "source": "scan",
            },
        )
        alternate_id = upsert_media(conn, {
            "path": "/movies/larger-unconverted-copy.mkv", "title": "Already Converted",
            "sort_title": "already converted", "year": 2023, "kind": "movie", "library": "Movies",
            "container": "mkv", "mime_type": "video/x-matroska", "size_bytes": 200,
            "source_fingerprint": "200:1", "source": "scan",
        })
        conn.commit()
    package = test_settings.transcode_dir / str(media_id) / version
    package.mkdir(parents=True)
    (package / "master.m3u8").write_text("#EXTM3U\n", encoding="utf-8")
    (test_settings.transcode_dir / str(media_id) / "current.json").write_text(
        f'{{"version":"{version}"}}\n',
        encoding="utf-8",
    )

    class FakeScanner:
        def scan(self, scan_conn, progress=None, commit=True):
            upsert_media(
                scan_conn,
                {
                    "path": "/movies/already-converted.mkv",
                    "title": "Already Converted",
                    "sort_title": "already converted",
                    "year": 2023,
                    "kind": "movie",
                    "library": "Movies",
                    "container": "mkv",
                    "mime_type": "video/x-matroska",
                    "size_bytes": 100,
                    "source_fingerprint": "100:201",
                    "audio_tracks": [{"index": 0, "codec": "ac3", "language": "eng"}],
                    "source": "scan",
                },
            )
            mark_duplicate_media(scan_conn)
            if commit:
                scan_conn.commit()
            return {"media": 1, "subtitles": 0, "pruned": 0, "repairs": 0, "episode_titles": 0, "duplicates": 0}

    monkeypatch.setattr(app_module, "settings", test_settings)
    monkeypatch.setattr(app_module, "scanner", FakeScanner())
    monkeypatch.setattr(app_module, "hls", HlsManager(test_settings))
    queued_rows = []
    monkeypatch.setattr(
        app_module,
        "queue_playback_conversion_rows",
        lambda rows, **_kwargs: queued_rows.extend(rows) or len(rows),
    )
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

        result = app_module.SCAN_JOBS["job"]["result"]
        assert result["playback_conversions_reconciled"] == 1
        assert result["playback_conversion_candidates"] == 0
        assert result["playback_conversions_queued"] == 0
        assert queued_rows == []
        with connect(test_settings.db_path) as conn:
            media = conn.execute(
                "SELECT hls_status, hls_version, playback_optimized_at FROM media WHERE id = ?",
                (media_id,),
            ).fetchone()
        assert (media["hls_status"], media["hls_version"]) == ("ready", version)
        assert media["playback_optimized_at"] is not None
        with connect(test_settings.db_path) as conn:
            alternate = conn.execute("SELECT duplicate_of_id FROM media WHERE id=?", (alternate_id,)).fetchone()
            assert alternate["duplicate_of_id"] == media_id
    finally:
        with app_module.SCAN_JOB_LOCK:
            app_module.SCAN_JOBS.clear()


def test_publish_staged_catalog_rekeys_music_album_ids(tmp_path, monkeypatch) -> None:
    test_settings = Settings(
        data_dir=tmp_path / "data",
        movies_dir=tmp_path / "movies",
        tv_dir=tmp_path / "tv",
        music_dir=tmp_path / "music",
        downloads_dir=tmp_path / "downloads",
        subtitles_dir=tmp_path / "subtitles",
    )
    init_db(test_settings)
    stage_path = tmp_path / "stage.sqlite"
    with connect(stage_path) as stage_conn:
        stage_conn.executescript(SCHEMA)
        media_id = upsert_media(
            stage_conn,
            {
                "path": "/music/Bach/Ultimate Bach/01.flac",
                "title": "Andante",
                "sort_title": "bach ultimate bach andante",
                "kind": "music",
                "library": "Music",
                "container": "flac",
                "mime_type": "audio/flac",
                "size_bytes": 10,
                "artist": "Johann Sebastian Bach",
                "album": "Ultimate Bach",
                "year": 2006,
                "source": "scan",
            },
        )
        stage_album_id = stage_conn.execute("SELECT album_id FROM media WHERE id = ?", (media_id,)).fetchone()["album_id"]
        assert stage_album_id
        stage_conn.commit()

    monkeypatch.setattr(app_module, "settings", test_settings)
    result = app_module.publish_staged_catalog(stage_path, set(), app_module.utcnow())

    with connect(test_settings.db_path) as conn:
        row = conn.execute("SELECT id, album_id FROM media WHERE path = ?", ("/music/Bach/Ultimate Bach/01.flac",)).fetchone()
        assert row is not None
        assert row["album_id"]
        album = conn.execute("SELECT art_media_id FROM albums WHERE id = ?", (row["album_id"],)).fetchone()
        assert album is not None
        if album["art_media_id"] is not None:
            assert int(album["art_media_id"]) == int(row["id"])
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert result["published"] == 1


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

        named = client.post("/api/auth/register", json={"username": "namedadmin", "password": "correct horse battery staple", "invitation_token": client.post("/api/admin/invitations", json={}).json()["token"]})
        assert named.status_code == 200
        assert named.json()["role"] == "admin"
    finally:
        object.__setattr__(app_module.settings, "admin_users", original_admin_users)
        app_module.app.dependency_overrides.clear()
        conn.close()
