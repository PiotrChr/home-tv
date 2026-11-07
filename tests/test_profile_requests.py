import sqlite3

from fastapi.testclient import TestClient

from hometv import app as app_module
from hometv.database import SCHEMA
from hometv.media import upsert_media


ONE_PIXEL_PNG = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/p9sAAAAASUVORK5CYII="
)


def test_profile_avatar_upload_and_delete(tmp_path) -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    original_data_dir = app_module.settings.data_dir
    object.__setattr__(app_module.settings, "data_dir", tmp_path)

    def override_db():
        yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        client = TestClient(app_module.app)
        register = client.post("/api/auth/register", json={"username": "avatar-user", "password": "correct horse battery staple"})
        assert register.status_code == 200

        uploaded = client.put("/api/settings/avatar", json={"data_url": ONE_PIXEL_PNG})
        assert uploaded.status_code == 200
        avatar_url = uploaded.json()["avatar_url"]
        assert avatar_url

        image = client.get(avatar_url)
        assert image.status_code == 200
        assert image.headers["content-type"] == "image/png"
        assert client.get("/api/me").json()["avatar_url"] == avatar_url

        cleared = client.delete("/api/settings/avatar")
        assert cleared.status_code == 200
        assert cleared.json()["avatar_url"] is None
        assert client.get(avatar_url).status_code == 404
    finally:
        object.__setattr__(app_module.settings, "data_dir", original_data_dir)
        app_module.app.dependency_overrides.clear()
        conn.close()


def test_movie_requests_can_be_created_and_marked_by_admin() -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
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
            "year": 1999,
            "source": "scan",
        },
    )
    conn.commit()

    def override_db():
        yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        admin = TestClient(app_module.app)
        regular = TestClient(app_module.app)
        assert admin.post("/api/auth/register", json={"username": "owner", "password": "correct horse battery staple"}).status_code == 200
        assert regular.post("/api/auth/register", json={"username": "regular", "password": "correct horse battery staple", "invitation_token": admin.post("/api/admin/invitations", json={}).json()["token"]}).status_code == 200

        exists = regular.post("/api/movie-requests", json={"title": "The Matrix", "year": "1999"})
        assert exists.status_code == 409

        created = regular.post(
            "/api/movie-requests",
            json={
                "title": "Missing Movie",
                "year": "2026",
                "provider": "TMDb",
                "external_url": "https://example.test/movie",
            },
        )
        assert created.status_code == 200
        assert created.json()["created"] is True
        request_id = created.json()["request"]["id"]

        duplicate = regular.post("/api/movie-requests", json={"title": "Missing Movie", "year": "2026"})
        assert duplicate.status_code == 200
        assert duplicate.json()["created"] is False
        assert duplicate.json()["request"]["id"] == request_id

        listed = admin.get("/api/admin/movie-requests").json()
        assert listed["counts"]["pending"] == 1
        assert listed["items"][0]["title"] == "Missing Movie"
        assert listed["items"][0]["user"]["username"] == "regular"

        missing_library = admin.patch(f"/api/admin/movie-requests/{request_id}", json={"status": "added"})
        assert missing_library.status_code == 409
        assert missing_library.json()["detail"]["code"] == "movie_not_in_library"
        assert missing_library.json()["detail"]["requires_confirmation"] is True

        handled = admin.patch(f"/api/admin/movie-requests/{request_id}", json={"status": "handled"})
        assert handled.status_code == 200
        assert handled.json()["request"]["status"] == "handled"
        assert handled.json()["request"]["handled_by_user"]["username"] == "owner"

        updated = admin.patch(f"/api/admin/movie-requests/{request_id}", json={"status": "added", "force": True})
        assert updated.status_code == 200
        assert updated.json()["request"]["status"] == "added"
        assert updated.json()["request"]["handled_by_user"]["username"] == "owner"

        notifications = regular.get("/api/notifications").json()
        assert notifications["unread_count"] >= 1
        assert notifications["items"][0]["event_type"] == "movie_request_added"
        assert notifications["items"][0]["metadata"]["movie_request_id"] == request_id
    finally:
        app_module.app.dependency_overrides.clear()
        conn.close()


def test_user_feedback_can_be_triaged_and_handled_by_admin() -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)

    def override_db():
        yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        admin = TestClient(app_module.app)
        regular = TestClient(app_module.app)
        assert admin.post("/api/auth/register", json={"username": "owner", "password": "correct horse battery staple"}).status_code == 200
        assert regular.post("/api/auth/register", json={"username": "viewer", "password": "correct horse battery staple", "invitation_token": admin.post("/api/admin/invitations", json={}).json()["token"]}).status_code == 200

        created = regular.post("/api/feedback", json={"message": "The subtitle button does nothing on my phone."})
        assert created.status_code == 200
        feedback_id = created.json()["feedback"]["id"]
        assert created.json()["feedback"]["status"] == "open"

        forbidden = regular.get("/api/admin/feedback")
        assert forbidden.status_code == 403

        sidebar = admin.get("/api/sidebar").json()["counts"]
        assert sidebar["feedback"] == 1

        listed = admin.get("/api/admin/feedback").json()
        assert listed["counts"]["open"] == 1
        assert listed["items"][0]["id"] == feedback_id
        assert listed["items"][0]["user"]["username"] == "viewer"

        seen = admin.patch(f"/api/admin/feedback/{feedback_id}", json={"status": "seen"})
        assert seen.status_code == 200
        assert seen.json()["feedback"]["status"] == "seen"
        assert seen.json()["feedback"]["handled_by_user"] is None

        handled = admin.patch(f"/api/admin/feedback/{feedback_id}", json={"status": "handled"})
        assert handled.status_code == 200
        assert handled.json()["feedback"]["status"] == "handled"
        assert handled.json()["feedback"]["handled_by_user"]["username"] == "owner"

        unresolved = admin.get("/api/admin/feedback").json()
        assert unresolved["items"] == []
        assert unresolved["counts"]["handled"] == 1

        notifications = regular.get("/api/notifications").json()
        assert notifications["unread_count"] >= 1
        assert notifications["items"][0]["event_type"] == "feedback_handled"
        assert notifications["items"][0]["metadata"]["feedback_id"] == feedback_id
    finally:
        app_module.app.dependency_overrides.clear()
        conn.close()
