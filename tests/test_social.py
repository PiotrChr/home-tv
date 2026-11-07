import sqlite3

from fastapi.testclient import TestClient

from hometv import app as app_module
from hometv.database import SCHEMA
from hometv.media import upsert_media


def test_friendship_recommendations_and_activity() -> None:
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
    conn.commit()

    def override_db():
        yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        alice = TestClient(app_module.app)
        bob = TestClient(app_module.app)
        charlie = TestClient(app_module.app)
        alice_user = alice.post(
            "/api/auth/register",
            json={"username": "alice", "password": "correct horse battery staple"},
        ).json()
        bob_user = bob.post(
            "/api/auth/register",
            json={"username": "bob", "password": "correct horse battery staple", "invitation_token": alice.post("/api/admin/invitations", json={}).json()["token"]},
        ).json()
        charlie_user = charlie.post(
            "/api/auth/register",
            json={"username": "charlie", "password": "correct horse battery staple", "invitation_token": alice.post("/api/admin/invitations", json={}).json()["token"]},
        ).json()

        bob.put(
            f"/api/media/{movie_id}/progress",
            json={"position_seconds": 55, "duration_seconds": 120, "event": "start"},
        )

        users = alice.get("/api/users").json()["items"]
        assert users[0]["id"] == charlie_user["id"]
        bob_directory = next(item for item in users if item["id"] == bob_user["id"])
        assert bob_directory["friendship_status"] == "none"
        bob_search = alice.get("/api/users", params={"q": "bo", "limit": 1}).json()
        assert bob_search["total"] == 1
        assert bob_search["items"][0]["id"] == bob_user["id"]

        blocked_recommendation = alice.post(
            f"/api/users/{bob_user['id']}/recommendations",
            json={"item_type": "media", "media_id": movie_id, "message": "Watch this"},
        )
        assert blocked_recommendation.status_code == 403
        blocked_activity = alice.get(f"/api/friends/{bob_user['id']}/activity")
        assert blocked_activity.status_code == 403
        private_profile = alice.get(f"/api/users/{bob_user['id']}/profile").json()
        assert private_profile["user"]["friendship_status"] == "none"
        assert private_profile["activity_visible"] is False
        assert private_profile["activity"] == []
        assert private_profile["taste_visible"] is False
        assert private_profile["taste"] is None

        request = alice.post(f"/api/users/{bob_user['id']}/friend-request")
        assert request.status_code == 200
        assert request.json()["friendship"]["status"] == "pending"
        bob_notifications = bob.get("/api/notifications").json()
        assert bob_notifications["unread_count"] == 1
        assert bob_notifications["items"][0]["event_type"] == "friend_request"

        bob_users = bob.get("/api/users").json()["items"]
        alice_directory = next(item for item in bob_users if item["id"] == alice_user["id"])
        assert alice_directory["friendship_status"] == "incoming"

        accepted = bob.post(f"/api/friends/{alice_directory['friendship_id']}/accept")
        assert accepted.status_code == 200
        assert accepted.json()["friendship"]["status"] == "accepted"
        alice_notifications = alice.get("/api/notifications").json()
        assert alice_notifications["items"][0]["event_type"] == "friend_request_accepted"

        recommendation = alice.post(
            f"/api/users/{bob_user['id']}/recommendations",
            json={"item_type": "media", "media_id": movie_id, "message": "Watch this"},
        )
        assert recommendation.status_code == 200
        assert recommendation.json()["recommendation"]["media"]["title"] == "Example Movie"

        incoming = bob.get("/api/recommendations").json()["incoming"]
        assert incoming[0]["from_user"]["username"] == "alice"
        assert incoming[0]["media"]["id"] == movie_id
        assert incoming[0]["message"] == "Watch this"
        bob_notifications = bob.get("/api/notifications").json()
        assert bob_notifications["items"][0]["event_type"] == "recommendation"
        assert bob_notifications["items"][0]["metadata"]["media_id"] == movie_id
        mark_read = bob.put("/api/notifications/read")
        assert mark_read.status_code == 200
        assert mark_read.json()["unread_count"] == 0

        activity = alice.get("/api/friends/activity").json()["items"]
        assert activity == []

        settings = bob.get("/api/settings").json()
        assert settings["show_activity"] is False
        assert settings["show_taste"] is False
        assert settings["language"] == "en"
        own_profile = bob.get(f"/api/users/{bob_user['id']}/profile").json()
        assert own_profile["taste_visible"] is True
        assert own_profile["taste"]["movie"] == ""
        updated_settings = bob.patch(
            "/api/settings",
            json={
                "show_activity": True,
                "show_taste": True,
                "language": "pl",
                "movie_taste_description": "slow science fiction and careful crime dramas",
                "music_taste_description": "late night jazz and ambient records",
            },
        )
        assert updated_settings.status_code == 200
        assert updated_settings.json()["show_activity"] is True
        assert updated_settings.json()["show_taste"] is True
        assert updated_settings.json()["language"] == "pl"
        assert bob.patch("/api/settings", json={"language": "xx"}).status_code == 400
        non_friend_profile = charlie.get(f"/api/users/{bob_user['id']}/profile").json()
        assert non_friend_profile["taste_visible"] is False
        assert non_friend_profile["taste"] is None

        activity = alice.get("/api/friends/activity").json()["items"]
        assert activity[0]["friend"]["username"] == "bob"
        assert activity[0]["media"]["title"] == "Example Movie"
        assert activity[0]["media"]["progress_seconds"] == 55
        public_profile = alice.get(f"/api/users/{bob_user['id']}/profile").json()
        assert public_profile["activity_visible"] is True
        assert public_profile["activity"][0]["title"] == "Example Movie"
        assert public_profile["taste_visible"] is True
        assert public_profile["taste"]["movie"] == "slow science fiction and careful crime dramas"
        assert public_profile["taste"]["music"] == "late night jazz and ambient records"
        assert public_profile["stats"]["activity_items"] == 1
        own_profile = alice.get(f"/api/users/{alice_user['id']}/profile").json()
        assert own_profile["user"]["friendship_status"] == "self"
    finally:
        app_module.app.dependency_overrides.clear()
        conn.close()


def test_taste_descriptions_accept_longer_notes() -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)

    def override_db():
        yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        client = TestClient(app_module.app)
        assert client.post(
            "/api/auth/register",
            json={"username": "listener", "password": "correct horse battery staple"},
        ).status_code == 200
        long_movie_taste = "m" * app_module.TASTE_DESCRIPTION_MAX_LENGTH
        long_music_taste = "u" * app_module.TASTE_DESCRIPTION_MAX_LENGTH
        response = client.patch(
            "/api/settings",
            json={
                "movie_taste_description": long_movie_taste,
                "music_taste_description": long_music_taste,
            },
        )
        assert response.status_code == 200
        body = response.json()
        assert body["movie_taste_description"] == long_movie_taste
        assert body["music_taste_description"] == long_music_taste

        too_long = client.patch(
            "/api/settings",
            json={"movie_taste_description": "x" * (app_module.TASTE_DESCRIPTION_MAX_LENGTH + 1)},
        )
        assert too_long.status_code == 422
    finally:
        app_module.app.dependency_overrides.clear()
        conn.close()
