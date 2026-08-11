import json
import sqlite3
from typing import Any

from fastapi.testclient import TestClient

from hometv import app as app_module
from hometv.database import SCHEMA
from hometv.media import upsert_media


def memory_db():
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


def add_movie(conn, title: str, year: int, rating: float = 8.0) -> int:
    media_id = upsert_media(
        conn,
        {
            "path": f"/movies/{title.lower().replace(' ', '-')}.mkv",
            "title": title,
            "sort_title": title.lower(),
            "kind": "movie",
            "library": "Movies",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": 10,
            "year": year,
            "rating": rating,
            "genres": ["Drama", "Sci-Fi"],
            "summary": f"{title} summary",
            "source": "scan",
        },
    )
    conn.commit()
    return media_id


def add_episode(conn, show: str, episode: str, year: int, rating: float = 8.0) -> int:
    media_id = upsert_media(
        conn,
        {
            "path": f"/tv/{show.lower().replace(' ', '-')}/{episode.lower().replace(' ', '-')}.mkv",
            "title": episode,
            "sort_title": episode.lower(),
            "kind": "tv",
            "library": "Series",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": 10,
            "year": year,
            "rating": rating,
            "genres": ["Drama"],
            "show_title": show,
            "season_number": 1,
            "episode_number": 1,
            "episode_title": episode,
            "summary": f"{show} {episode} summary",
            "source": "scan",
        },
    )
    conn.commit()
    return media_id


def add_track(conn, title: str, artist: str, album: str, year: int) -> int:
    media_id = upsert_media(
        conn,
        {
            "path": f"/music/{artist.lower().replace(' ', '-')}/{album.lower().replace(' ', '-')}/{title.lower().replace(' ', '-')}.flac",
            "title": title,
            "sort_title": title.lower(),
            "kind": "music",
            "library": "Music",
            "container": "flac",
            "mime_type": "audio/flac",
            "size_bytes": 10,
            "year": year,
            "artist": artist,
            "album": album,
            "track": 1,
            "source": "scan",
        },
    )
    conn.commit()
    return media_id


def set_ai_settings(enabled: bool = True) -> tuple[str, str, str]:
    original = (
        app_module.settings.ai_api_url,
        app_module.settings.ai_api_key,
        app_module.settings.ai_api_model,
    )
    object.__setattr__(app_module.settings, "ai_api_url", "https://api.deepseek.com/v1" if enabled else "")
    object.__setattr__(app_module.settings, "ai_api_key", "test-key" if enabled else "")
    object.__setattr__(app_module.settings, "ai_api_model", "deepseek-v4-flash" if enabled else "")
    return original


def restore_ai_settings(original: tuple[str, str, str]) -> None:
    object.__setattr__(app_module.settings, "ai_api_url", original[0])
    object.__setattr__(app_module.settings, "ai_api_key", original[1])
    object.__setattr__(app_module.settings, "ai_api_model", original[2])


def test_media_preference_sets_rating_and_seen_state() -> None:
    conn = memory_db()
    movie_id = add_movie(conn, "Preference Movie", 2025)

    def override_db():
        yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        client = TestClient(app_module.app)
        assert client.post("/api/auth/register", json={"username": "rater", "password": "correct horse battery staple"}).status_code == 200

        preference = client.put(f"/api/media/{movie_id}/preference", json={"rating": 9, "seen": True})
        assert preference.status_code == 200
        body = preference.json()
        assert body["user_rating"] == 9
        assert body["completed"] == 1
        assert body["seen_at"]

        media = client.get(f"/api/media/{movie_id}").json()
        assert media["user_rating"] == 9
        assert media["user_seen"] is True

        cleared = client.put(f"/api/media/{movie_id}/preference", json={"rating": None, "seen": False}).json()
        assert cleared["user_rating"] is None
        assert cleared["completed"] == 0
        assert cleared["seen_at"] is None
    finally:
        app_module.app.dependency_overrides.clear()
        conn.close()


def test_ai_recommendation_uses_taste_watched_and_list_context(monkeypatch) -> None:
    conn = memory_db()
    watched_id = add_movie(conn, "Watched Signal", 2020, rating=7.5)
    listed_id = add_movie(conn, "Already Listed", 2021, rating=8.0)
    candidate_id = add_movie(conn, "Recommended Choice", 2024, rating=9.1)
    original_ai = set_ai_settings(True)

    async def fake_request(messages: list[dict[str, str]]) -> dict[str, Any]:
        assert app_module.ai_chat_completions_url() == "https://api.deepseek.com/v1/chat/completions"
        payload = json.loads(messages[1]["content"])
        assert "slow, thoughtful science fiction" in payload["taste_description"]
        assert any("Watched Signal" in item for item in payload["watched_movies"])
        assert any("Already Listed" in item for item in payload["list_items"])
        assert all("Already Listed" not in item for item in payload["candidate_movies"])
        return {
            "media_id": candidate_id,
            "title": "Recommended Choice",
            "reason": "Matches the user's taste and avoids the active list.",
            "question": "Is this title ok, or should I tune the mood?",
        }

    def override_db():
        yield conn

    monkeypatch.setattr(app_module, "request_ai_recommendation", fake_request)
    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        client = TestClient(app_module.app)
        assert client.post("/api/auth/register", json={"username": "ai-user", "password": "correct horse battery staple"}).status_code == 200
        settings = client.patch(
            "/api/settings",
            json={"movie_taste_description": "slow, thoughtful science fiction"},
        )
        assert settings.status_code == 200
        assert settings.json()["ai_enabled"] is True
        assert settings.json()["movie_taste_description"] == "slow, thoughtful science fiction"

        assert client.put(f"/api/media/{watched_id}/preference", json={"rating": 8, "seen": True}).status_code == 200
        custom_list = client.post("/api/lists", json={"name": "Tonight", "kind": "custom"}).json()
        assert client.post(
            f"/api/lists/{custom_list['id']}/items",
            json={"item_type": "media", "media_id": listed_id},
        ).status_code == 200

        recommendation = client.post(
            "/api/ai/recommendations",
            json={"list_id": custom_list["id"], "guidance": "not too intense"},
        )
        assert recommendation.status_code == 200
        body = recommendation.json()
        assert body["item"]["id"] == candidate_id
        assert body["reason"] == "Matches the user's taste and avoids the active list."
        assert "tune the mood" in body["question"]
        assert body["source"] == "ai"
    finally:
        restore_ai_settings(original_ai)
        app_module.app.dependency_overrides.clear()
        conn.close()


def test_ai_recommendation_without_list_reads_all_lists_without_excluding_them(monkeypatch) -> None:
    conn = memory_db()
    listed_id = add_movie(conn, "Listed Candidate", 2022, rating=8.2)
    candidate_id = add_movie(conn, "Global Pick", 2024, rating=9.2)
    original_ai = set_ai_settings(True)

    async def fake_request(messages: list[dict[str, str]]) -> dict[str, Any]:
        payload = json.loads(messages[1]["content"])
        assert payload["active_list"] == "All lists"
        assert any("Weekend Queue" in item and "Listed Candidate" in item for item in payload["list_items"])
        assert any("Listed Candidate" in item for item in payload["candidate_movies"])
        return {
            "media_id": candidate_id,
            "title": "Global Pick",
            "reason": "Uses the full library context.",
            "question": "Is this title ok?",
        }

    def override_db():
        yield conn

    monkeypatch.setattr(app_module, "request_ai_recommendation", fake_request)
    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        client = TestClient(app_module.app)
        assert client.post("/api/auth/register", json={"username": "global-ai", "password": "correct horse battery staple"}).status_code == 200
        custom_list = client.post("/api/lists", json={"name": "Weekend Queue", "kind": "custom"}).json()
        assert client.post(
            f"/api/lists/{custom_list['id']}/items",
            json={"item_type": "media", "media_id": listed_id},
        ).status_code == 200

        recommendation = client.post("/api/ai/recommendations", json={})
        assert recommendation.status_code == 200
        body = recommendation.json()
        assert body["item"]["id"] == candidate_id
        assert body["source"] == "ai"
    finally:
        restore_ai_settings(original_ai)
        app_module.app.dependency_overrides.clear()
        conn.close()


def test_ai_recommendation_can_scope_to_series_from_movie_taste(monkeypatch) -> None:
    conn = memory_db()
    movie_id = add_movie(conn, "Movie Signal", 2020, rating=8.5)
    episode_id = add_episode(conn, "Recommended Show", "Pilot", 2024, rating=9.4)
    add_movie(conn, "Movie Candidate", 2025, rating=9.9)
    original_ai = set_ai_settings(True)

    async def fake_request(messages: list[dict[str, str]]) -> dict[str, Any]:
        payload = json.loads(messages[1]["content"])
        assert payload["media_kind"] == "series"
        assert "patient mystery shows" in payload["taste_description"]
        assert any("Movie Signal" in item for item in payload["watched_titles"])
        assert any("Recommended Show" in item for item in payload["candidate_titles"])
        assert all("Movie Candidate" not in item for item in payload["candidate_titles"])
        return {
            "media_id": episode_id,
            "title": "Recommended Show",
            "reason": "Series-specific pick.",
            "question": "Start this show?",
        }

    def override_db():
        yield conn

    monkeypatch.setattr(app_module, "request_ai_recommendation", fake_request)
    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        client = TestClient(app_module.app)
        assert client.post("/api/auth/register", json={"username": "series-ai", "password": "correct horse battery staple"}).status_code == 200
        assert client.patch("/api/settings", json={"movie_taste_description": "patient mystery shows"}).status_code == 200
        assert client.put(f"/api/media/{movie_id}/preference", json={"rating": 9, "seen": True}).status_code == 200

        recommendation = client.post("/api/ai/recommendations", json={"media_kind": "series"})
        assert recommendation.status_code == 200
        body = recommendation.json()
        assert body["media_kind"] == "series"
        assert body["item"]["id"] == episode_id
        assert body["item"]["kind"] == "tv"
    finally:
        restore_ai_settings(original_ai)
        app_module.app.dependency_overrides.clear()
        conn.close()


def test_ai_recommendation_can_scope_to_music_taste(monkeypatch) -> None:
    conn = memory_db()
    track_id = add_track(conn, "Recommended Track", "Example Artist", "Example Album", 2024)
    add_movie(conn, "Movie Candidate", 2025, rating=9.9)
    original_ai = set_ai_settings(True)

    async def fake_request(messages: list[dict[str, str]]) -> dict[str, Any]:
        payload = json.loads(messages[1]["content"])
        assert payload["media_kind"] == "music"
        assert "noisy ambient records" in payload["taste_description"]
        assert any("Recommended Track" in item for item in payload["candidate_titles"])
        assert all("Movie Candidate" not in item for item in payload["candidate_titles"])
        return {
            "media_id": track_id,
            "title": "Recommended Track",
            "reason": "Music-specific pick.",
            "question": "Play this track?",
        }

    def override_db():
        yield conn

    monkeypatch.setattr(app_module, "request_ai_recommendation", fake_request)
    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        client = TestClient(app_module.app)
        assert client.post("/api/auth/register", json={"username": "music-ai", "password": "correct horse battery staple"}).status_code == 200
        settings = client.patch("/api/settings", json={"music_taste_description": "noisy ambient records"})
        assert settings.status_code == 200
        assert settings.json()["music_taste_description"] == "noisy ambient records"

        recommendation = client.post("/api/ai/recommendations", json={"media_kind": "music"})
        assert recommendation.status_code == 200
        body = recommendation.json()
        assert body["media_kind"] == "music"
        assert body["item"]["id"] == track_id
        assert body["item"]["kind"] == "music"
    finally:
        restore_ai_settings(original_ai)
        app_module.app.dependency_overrides.clear()
        conn.close()


def test_ai_list_draft_creates_single_temporary_music_playlist(monkeypatch) -> None:
    conn = memory_db()
    first_track = add_track(conn, "Rain Window", "Night Group", "Quiet Rooms", 2024)
    second_track = add_track(conn, "Low Lamps", "Night Group", "Quiet Rooms", 2024)
    replacement_track = add_track(conn, "Late Train", "Signal Ensemble", "After Hours", 2023)
    original_ai = set_ai_settings(True)

    async def fake_request(messages: list[dict[str, str]]) -> dict[str, Any]:
        payload = json.loads(messages[1]["content"])
        assert payload["media_kind"] == "music"
        assert payload["temporary_playlist"] is True
        assert "rainy night" in payload["user_idea"]
        assert "low-light instrumentals" in payload["taste_description"]
        assert any("Rain Window" in item for item in payload["candidate_titles"])
        return {
            "name": "Rainy Night",
            "description": "Low-light tracks from the local library.",
            "media_ids": [first_track, second_track],
        }

    def override_db():
        yield conn

    monkeypatch.setattr(app_module, "request_ai_recommendation", fake_request)
    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        client = TestClient(app_module.app)
        assert client.post("/api/auth/register", json={"username": "list-ai", "password": "correct horse battery staple"}).status_code == 200
        assert client.patch("/api/settings", json={"music_taste_description": "low-light instrumentals"}).status_code == 200

        draft_response = client.post(
            "/api/ai/lists/draft",
            json={"media_kind": "music", "idea": "rainy night", "temporary": True},
        )
        assert draft_response.status_code == 200
        draft = draft_response.json()
        assert draft["media_kind"] == "music"
        assert draft["temporary"] is True
        assert draft["media_ids"] == [first_track, second_track]
        assert [item["id"] for item in draft["items"]] == [first_track, second_track]

        created_response = client.post(
            "/api/ai/lists/commit",
            json={"name": draft["name"], "media_kind": "music", "media_ids": draft["media_ids"], "temporary": True},
        )
        assert created_response.status_code == 200
        created = created_response.json()
        assert created["name"] == "Temporary AI playlist"
        assert created["kind"] == "listening"
        assert created["is_temporary"] is True
        assert [item["media"]["id"] for item in created["items"]] == [first_track, second_track]

        replacement = client.post(
            "/api/ai/lists/commit",
            json={
                "name": "Replacement",
                "media_kind": "music",
                "media_ids": [replacement_track],
                "temporary": True,
            },
        ).json()
        lists = client.get("/api/lists").json()["items"]
        temporary_lists = [item for item in lists if item["is_temporary"]]
        assert len(temporary_lists) == 1
        assert temporary_lists[0]["id"] == replacement["id"]
        assert temporary_lists[0]["items"][0]["media"]["id"] == replacement_track
        assert all(item["id"] != created["id"] for item in lists)
    finally:
        restore_ai_settings(original_ai)
        app_module.app.dependency_overrides.clear()
        conn.close()


def test_ai_label_cleanup_updates_dirty_scan_labels(monkeypatch) -> None:
    conn = memory_db()
    movie_id = add_movie(conn, "The Matrix 1999 1080p BluRay x264 PMEDIA", 1999)
    clean_movie_id = add_movie(conn, "Quiet Film", 2022)
    track_id = add_track(
        conn,
        "01 - Young And Foolish",
        "Tony Bennett & Bill Evans",
        "The Tony Bennett Bill Evans Album (2023) (2023) FLAC [PMEDIA] ⭐",
        2023,
    )
    conn.execute(
        "UPDATE media SET parent_title = ? WHERE id = ?",
        (
            "Tony Bennett & Bill Evans - The Tony Bennett Bill Evans Album (2023) (2023) [16Bit-44.1kHz] FLAC [PMEDIA] ⭐",
            track_id,
        ),
    )
    conn.commit()
    original_ai = set_ai_settings(True)

    def fake_label_batch(items: list[dict[str, Any]]) -> dict[str, Any]:
        ids = {item["id"] for item in items}
        assert movie_id in ids
        assert clean_movie_id in ids
        assert track_id in ids
        return {
            "items": [
                {"id": movie_id, "title": "The Matrix", "year": 1999},
                {"id": clean_movie_id, "title": "Quiet Film", "year": 2022},
                {
                    "id": track_id,
                    "artist": "Tony Bennett & Bill Evans",
                    "album": "The Tony Bennett Bill Evans Album",
                    "title": "Young And Foolish",
                    "track": 1,
                    "year": 2023,
                },
            ]
    }

    monkeypatch.setattr(app_module, "request_ai_label_batch", fake_label_batch)
    monkeypatch.setattr(app_module, "fetch_remote_art_for_clean_item", lambda _conn, _item: False)
    try:
        result = app_module.run_ai_label_cleanup(conn)
        assert result["ai_labels"] == 3
        movie = conn.execute("SELECT * FROM media WHERE id = ?", (movie_id,)).fetchone()
        clean_movie = conn.execute("SELECT * FROM media WHERE id = ?", (clean_movie_id,)).fetchone()
        track = conn.execute("SELECT * FROM media WHERE id = ?", (track_id,)).fetchone()
        assert movie["title"] == "The Matrix"
        assert movie["sort_title"] == "matrix"
        assert movie["label_dirty"] == 0
        assert movie["label_cleaned_at"]
        assert clean_movie["label_dirty"] == 0
        assert track["album"] == "The Tony Bennett Bill Evans Album"
        assert track["title"] == "Young And Foolish"
        assert track["parent_title"] is None
        assert track["label_dirty"] == 0

        def fail_if_called(_items: list[dict[str, Any]]) -> dict[str, Any]:
            raise AssertionError("clean labels should not be sent again")

        monkeypatch.setattr(app_module, "request_ai_label_batch", fail_if_called)
        second = app_module.run_ai_label_cleanup(conn)
        assert second["ai_labels"] == 0
    finally:
        restore_ai_settings(original_ai)
        conn.close()


def test_ai_label_cleanup_rechecks_noisy_clean_labels_and_keeps_uncertain_dirty(monkeypatch) -> None:
    conn = memory_db()
    noisy_clean_id = add_movie(conn, "2001.A.Space.Odyssey.1968 [YTS.AM]", 1968)
    uncertain_id = add_movie(conn, "Unknown.Release.1080p-GROUP", 2024)
    conn.execute(
        "UPDATE media SET label_dirty = 0, label_cleaned_at = ? WHERE id IN (?, ?)",
        ("2026-01-01T00:00:00+00:00", noisy_clean_id, uncertain_id),
    )
    conn.commit()
    original_ai = set_ai_settings(True)
    fetched_art: list[int] = []

    def fake_label_batch(items: list[dict[str, Any]]) -> dict[str, Any]:
        ids = {item["id"] for item in items}
        assert noisy_clean_id in ids
        assert uncertain_id in ids
        assert all(item.get("path") for item in items)
        return {
            "items": [
                {
                    "id": noisy_clean_id,
                    "status": "clean",
                    "confidence": 0.96,
                    "title": "2001: A Space Odyssey",
                    "year": 1968,
                },
                {
                    "id": uncertain_id,
                    "status": "uncertain",
                    "confidence": 0.42,
                    "title": None,
                    "year": None,
                },
            ]
        }

    def fake_fetch_art(_conn, item):
        fetched_art.append(item["id"])
        return True

    monkeypatch.setattr(app_module, "request_ai_label_batch", fake_label_batch)
    monkeypatch.setattr(app_module, "fetch_remote_art_for_clean_item", fake_fetch_art)
    try:
        result = app_module.run_ai_label_cleanup(conn)
        assert result["ai_labels"] == 1
        assert result["ai_label_requeued"] == 2
        assert result["ai_label_artwork"] == 1
        cleaned = conn.execute("SELECT * FROM media WHERE id = ?", (noisy_clean_id,)).fetchone()
        uncertain = conn.execute("SELECT * FROM media WHERE id = ?", (uncertain_id,)).fetchone()
        assert cleaned["title"] == "2001: A Space Odyssey"
        assert cleaned["label_dirty"] == 0
        assert uncertain["label_dirty"] == 1
        assert uncertain["label_cleaned_at"] == "2026-01-01T00:00:00+00:00"
        assert fetched_art == [noisy_clean_id]
    finally:
        restore_ai_settings(original_ai)
        conn.close()


def test_ai_label_cleanup_refreshes_missing_synopsis_and_art_after_clean_label(monkeypatch, tmp_path) -> None:
    conn = memory_db()
    movie_id = add_movie(conn, "2001.A.Space.Odyssey.1968 [YTS.AM]", 1968)
    conn.execute("UPDATE media SET summary = NULL, art_path = NULL WHERE id = ?", (movie_id,))
    conn.commit()
    original_ai = set_ai_settings(True)
    metadata_calls: list[int] = []

    def fake_label_batch(_items: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "items": [
                {
                    "id": movie_id,
                    "status": "clean",
                    "confidence": 0.97,
                    "title": "2001: A Space Odyssey",
                    "year": 1968,
                }
            ]
        }

    def fake_metadata(item: dict[str, Any]) -> dict[str, Any]:
        metadata_calls.append(int(item["id"]))
        return {
            "summary": "Humanity finds a mysterious artifact and follows it beyond Jupiter.",
            "poster_url": "https://image.example.test/space-odyssey.jpg",
        }

    def fake_download(download_conn, media_id: int, image_url: str) -> bool:
        assert media_id == movie_id
        assert image_url.endswith("space-odyssey.jpg")
        art_path = tmp_path / f"{media_id}.jpg"
        art_path.write_bytes(b"poster")
        download_conn.execute("UPDATE media SET art_path = ?, updated_at = ? WHERE id = ?", (str(art_path), app_module.utcnow(), media_id))
        return True

    monkeypatch.setattr(app_module, "request_ai_label_batch", fake_label_batch)
    monkeypatch.setattr(app_module, "fetch_tmdb_clean_metadata", fake_metadata)
    monkeypatch.setattr(app_module, "download_remote_art", fake_download)
    try:
        result = app_module.run_ai_label_cleanup(conn)
        movie = conn.execute("SELECT * FROM media WHERE id = ?", (movie_id,)).fetchone()
        assert result["ai_labels"] == 1
        assert result["ai_label_metadata"] == 1
        assert result["ai_label_artwork"] == 1
        assert metadata_calls == [movie_id]
        assert movie["summary"] == "Humanity finds a mysterious artifact and follows it beyond Jupiter."
        assert movie["metadata_source"] == "tmdb"
        assert movie["art_path"] and movie["art_path"].endswith(".jpg")
    finally:
        restore_ai_settings(original_ai)
        conn.close()


def test_ai_label_cleanup_replaces_generated_video_art(monkeypatch, tmp_path) -> None:
    conn = memory_db()
    movie_id = add_movie(conn, "Generated Frame Movie", 2025)
    generated_art = tmp_path / f"{movie_id}-thumb.jpg"
    generated_art.write_bytes(b"generated")
    conn.execute(
        "UPDATE media SET art_path = ?, art_source = ? WHERE id = ?",
        (str(generated_art), "generated", movie_id),
    )
    conn.commit()
    original_ai = set_ai_settings(True)
    metadata_calls: list[int] = []

    def fake_label_batch(_items: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "items": [
                {
                    "id": movie_id,
                    "status": "clean",
                    "confidence": 0.97,
                    "title": "Generated Frame Movie",
                    "year": 2025,
                }
            ]
        }

    def fake_metadata(item: dict[str, Any]) -> dict[str, Any]:
        metadata_calls.append(int(item["id"]))
        return {"poster_url": "https://image.example.test/proper-poster.jpg"}

    def fake_download(download_conn, media_id: int, image_url: str) -> bool:
        assert media_id == movie_id
        assert image_url.endswith("proper-poster.jpg")
        art_path = tmp_path / f"{media_id}.jpg"
        art_path.write_bytes(b"proper")
        download_conn.execute(
            "UPDATE media SET art_path = ?, art_source = ?, updated_at = ? WHERE id = ?",
            (str(art_path), "remote", app_module.utcnow(), media_id),
        )
        return True

    monkeypatch.setattr(app_module, "request_ai_label_batch", fake_label_batch)
    monkeypatch.setattr(app_module, "fetch_tmdb_clean_metadata", fake_metadata)
    monkeypatch.setattr(app_module, "download_remote_art", fake_download)
    try:
        result = app_module.run_ai_label_cleanup(conn)
        movie = conn.execute("SELECT * FROM media WHERE id = ?", (movie_id,)).fetchone()
        assert result["ai_label_artwork"] == 1
        assert metadata_calls == [movie_id]
        assert movie["art_path"].endswith(".jpg")
        assert not movie["art_path"].endswith("-thumb.jpg")
        assert movie["art_source"] == "remote"
    finally:
        restore_ai_settings(original_ai)
        conn.close()


def test_ai_label_cleanup_fetches_music_album_cover_after_clean_label(monkeypatch, tmp_path) -> None:
    conn = memory_db()
    noisy_album = "Ultimate Bach The Essential Masterpieces Box Set (2006) {FLAC}"
    track_id = add_track(conn, "Concerto For Two Violins", "Johann Sebastian Bach", noisy_album, 2006)
    album_id = conn.execute("SELECT album_id FROM media WHERE id = ?", (track_id,)).fetchone()["album_id"]
    original_ai = set_ai_settings(True)
    art_queries: list[str] = []

    def fake_label_batch(_items: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "items": [
                {
                    "id": track_id,
                    "status": "clean",
                    "confidence": 0.96,
                    "artist": "Johann Sebastian Bach",
                    "album": "Ultimate Bach: The Essential Masterpieces",
                    "title": "Concerto for Two Violins",
                    "track": 1,
                    "year": 2006,
                }
            ]
        }

    def fake_music_art(item: dict[str, Any]) -> str:
        art_queries.append(str(item.get("album")))
        return "https://is1-ssl.mzstatic.com/image/thumb/Music/cover/100x100bb.jpg"

    def fake_download(download_conn, media_id: int, _image_url: str) -> bool:
        assert media_id == track_id
        art_path = tmp_path / f"{media_id}.jpg"
        art_path.write_bytes(b"cover")
        download_conn.execute("UPDATE media SET art_path = ?, updated_at = ? WHERE id = ?", (str(art_path), app_module.utcnow(), media_id))
        return True

    monkeypatch.setattr(app_module, "request_ai_label_batch", fake_label_batch)
    monkeypatch.setattr(app_module, "fetch_itunes_music_art_url", fake_music_art)
    monkeypatch.setattr(app_module, "download_remote_art", fake_download)
    try:
        result = app_module.run_ai_label_cleanup(conn)
        track = conn.execute("SELECT * FROM media WHERE id = ?", (track_id,)).fetchone()
        album = conn.execute("SELECT * FROM albums WHERE id = ?", (album_id,)).fetchone()
        assert result["ai_labels"] == 1
        assert result["ai_label_metadata"] == 0
        assert result["ai_label_artwork"] == 1
        assert art_queries == ["Ultimate Bach: The Essential Masterpieces"]
        assert track["art_path"] and track["art_path"].endswith(".jpg")
        assert album["art_media_id"] == track_id
    finally:
        restore_ai_settings(original_ai)
        conn.close()


def test_ai_label_cleanup_does_not_mark_noisy_ai_result_clean(monkeypatch) -> None:
    conn = memory_db()
    movie_id = add_movie(conn, "Noisy Candidate", 2024)
    original_ai = set_ai_settings(True)

    def fake_label_batch(_items: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "items": [
                {
                    "id": movie_id,
                    "status": "clean",
                    "confidence": 0.91,
                    "title": "Noisy Candidate [YTS.AM]",
                    "year": 2024,
                }
            ]
        }

    monkeypatch.setattr(app_module, "request_ai_label_batch", fake_label_batch)
    monkeypatch.setattr(app_module, "fetch_remote_art_for_clean_item", lambda _conn, _item: False)
    try:
        result = app_module.run_ai_label_cleanup(conn)
        movie = conn.execute("SELECT * FROM media WHERE id = ?", (movie_id,)).fetchone()
        assert result["ai_labels"] == 0
        assert movie["label_dirty"] == 1
    finally:
        restore_ai_settings(original_ai)
        conn.close()


def test_ai_label_cleanup_force_all_sends_clean_labels_and_logs(monkeypatch) -> None:
    conn = memory_db()
    movie_id = add_movie(conn, "Quiet Film", 2022)
    conn.execute(
        "UPDATE media SET label_dirty = 0, label_cleaned_at = ? WHERE id = ?",
        ("2026-01-01T00:00:00+00:00", movie_id),
    )
    conn.commit()
    original_ai = set_ai_settings(True)

    def fake_label_batch(items: list[dict[str, Any]]) -> dict[str, Any]:
        assert [item["id"] for item in items] == [movie_id]
        return {
            "items": [
                {
                    "id": movie_id,
                    "status": "clean",
                    "confidence": 0.95,
                    "title": "Quiet Film",
                    "year": 2022,
                }
            ]
        }

    monkeypatch.setattr(app_module, "request_ai_label_batch", fake_label_batch)
    monkeypatch.setattr(app_module, "fetch_remote_art_for_clean_item", lambda _conn, _item: False)
    try:
        result = app_module.run_ai_label_cleanup(conn, force_all=True, include_log=True)
        assert result["ai_labels"] == 1
        assert result["ai_label_total"] == 1
        assert result["ai_label_requeued"] == 0
        assert result["ai_label_log"][0]["status"] == "unchanged"
    finally:
        restore_ai_settings(original_ai)
        conn.close()


def test_ai_label_cleanup_streams_batch_error_details(monkeypatch) -> None:
    conn = memory_db()
    movie_id = add_movie(conn, "Broken AI Movie", 2024)
    original_ai = set_ai_settings(True)
    events: list[tuple[dict[str, Any], dict[str, Any]]] = []

    def fake_label_batch(_items: list[dict[str, Any]]) -> dict[str, Any]:
        raise RuntimeError("provider rejected cleanup payload")

    monkeypatch.setattr(app_module, "request_ai_label_batch", fake_label_batch)
    try:
        result = app_module.run_ai_label_cleanup(
            conn,
            force_all=True,
            include_log=True,
            log_callback=lambda entry, summary: events.append((entry, dict(summary))),
        )
        assert result["ai_label_errors"] == 1
        assert len(events) == 1
        entry, summary = events[0]
        assert entry["status"] == "error"
        assert entry["error_type"] == "RuntimeError"
        assert "provider rejected cleanup payload" in entry["message"]
        assert entry["item_count"] == 1
        assert entry["ids"] == [movie_id]
        assert entry["samples"][0]["id"] == movie_id
        assert summary["ai_label_errors"] == 1
    finally:
        restore_ai_settings(original_ai)
        conn.close()


def test_ai_label_cleanup_cleans_noisy_music_album_examples(monkeypatch) -> None:
    conn = memory_db()
    examples = [
        (
            "Ultimate Bach The Essential Masterpieces Box Set (2006) {FLAC}",
            "Ultimate Bach: The Essential Masterpieces",
            "Various Artists",
            2006,
        ),
        ("Greatest Hits (2CD) {SM 15188-1 15188-2}", "Greatest Hits", "Example Artist", 1998),
        (
            "HIStory Past, Present and Future, Book I (2CD) {EPC 474709 2}",
            "HIStory: Past, Present and Future, Book I",
            "Michael Jackson",
            1995,
        ),
        ("King Of Pop (3CD) {EPC 88697356532}", "King of Pop", "Michael Jackson", 2008),
        (
            "King Of Pop (Italian Fans' Selection) (2CD) {EPC 88697356382}",
            "King of Pop",
            "Michael Jackson",
            2008,
        ),
        ("The Essential (U.S. Version) (2CD) {EPC LEGACY 520422 2}", "The Essential", "Michael Jackson", 2005),
        ("In The Closet (Australian CDM) {EPC 657934 5}", "In the Closet", "Michael Jackson", 1992),
    ]
    expected_by_id: dict[int, tuple[str, str, int]] = {}
    for index, (noisy_album, clean_album, artist, year) in enumerate(examples, start=1):
        media_id = add_track(conn, f"Track {index}", artist, noisy_album, year)
        conn.execute(
            "UPDATE media SET label_dirty = 0, label_cleaned_at = ? WHERE id = ?",
            ("2026-01-01T00:00:00+00:00", media_id),
        )
        expected_by_id[media_id] = (clean_album, artist, year)
    conn.commit()
    original_ai = set_ai_settings(True)

    def fake_label_batch(items: list[dict[str, Any]]) -> dict[str, Any]:
        ids = {int(item["id"]) for item in items}
        assert ids == set(expected_by_id)
        assert all("{" in str(item["album"]) or "CD" in str(item["album"]) for item in items)
        return {
            "items": [
                {
                    "id": media_id,
                    "status": "clean",
                    "confidence": 0.95,
                    "artist": artist,
                    "album": clean_album,
                    "title": f"Track {index}",
                    "track": index,
                    "year": year,
                }
                for index, (media_id, (clean_album, artist, year)) in enumerate(expected_by_id.items(), start=1)
            ]
        }

    monkeypatch.setattr(app_module, "request_ai_label_batch", fake_label_batch)
    monkeypatch.setattr(app_module, "fetch_remote_art_for_clean_item", lambda _conn, _item: False)
    try:
        result = app_module.run_ai_label_cleanup(conn)
        assert result["ai_labels"] == len(examples)
        assert result["ai_label_requeued"] == len(examples)
        rows = conn.execute("SELECT * FROM media ORDER BY id").fetchall()
        assert len(rows) == len(examples)
        for row in rows:
            clean_album, _artist, _year = expected_by_id[int(row["id"])]
            assert row["album"] == clean_album
            assert row["label_dirty"] == 0
            assert row["label_cleaned_at"]
            assert not app_module.ai_label_text_has_release_noise(row["album"])

        def fail_if_called(_items: list[dict[str, Any]]) -> dict[str, Any]:
            raise AssertionError("cleaned album examples should not be sent again")

        monkeypatch.setattr(app_module, "request_ai_label_batch", fail_if_called)
        second = app_module.run_ai_label_cleanup(conn)
        assert second["ai_labels"] == 0
        assert second["ai_label_requeued"] == 0
    finally:
        restore_ai_settings(original_ai)
        conn.close()


def test_ai_label_cleanup_propagates_album_label_to_sibling_tracks(monkeypatch) -> None:
    conn = memory_db()
    noisy_album = "Ultimate Bach The Essential Masterpieces Box Set (2006) {FLAC}"
    clean_album = "Ultimate Bach: The Essential Masterpieces"
    first_id = add_track(conn, "Concerto For Two Violins", "Johann Sebastian Bach", noisy_album, 2006)
    second_id = add_track(conn, "Goldberg Variations", "Johann Sebastian Bach", noisy_album, 2006)
    original_album_ids = {
        row["album_id"]
        for row in conn.execute("SELECT album_id FROM media WHERE id IN (?, ?)", (first_id, second_id)).fetchall()
    }
    assert len(original_album_ids) == 1
    album_id = next(iter(original_album_ids))
    original_ai = set_ai_settings(True)

    def fake_label_batch(items: list[dict[str, Any]]) -> dict[str, Any]:
        assert {int(item["id"]) for item in items} == {first_id, second_id}
        return {
            "items": [
                {
                    "id": first_id,
                    "status": "clean",
                    "confidence": 0.96,
                    "artist": "Johann Sebastian Bach",
                    "album": clean_album,
                    "title": "Concerto for Two Violins",
                    "track": 1,
                    "year": 2006,
                }
            ]
        }

    monkeypatch.setattr(app_module, "request_ai_label_batch", fake_label_batch)
    monkeypatch.setattr(app_module, "fetch_remote_art_for_clean_item", lambda _conn, _item: False)
    try:
        result = app_module.run_ai_label_cleanup(conn)
        assert result["ai_labels"] == 1
        first = conn.execute("SELECT * FROM media WHERE id = ?", (first_id,)).fetchone()
        second = conn.execute("SELECT * FROM media WHERE id = ?", (second_id,)).fetchone()
        assert first["album_id"] == album_id
        assert second["album_id"] == album_id
        assert first["album"] == clean_album
        assert second["album"] == clean_album
        assert second["artist"] == "Johann Sebastian Bach"
        assert second["year"] == 2006
        assert first["label_dirty"] == 0
        assert second["label_dirty"] == 1
        album = conn.execute("SELECT * FROM albums WHERE id = ?", (album_id,)).fetchone()
        assert album["artist"] == "Johann Sebastian Bach"
        assert album["title"] == clean_album

        def override_db():
            yield conn

        app_module.app.dependency_overrides[app_module.db] = override_db
        client = TestClient(app_module.app)
        assert client.post("/api/auth/register", json={"username": "album-cleanup", "password": "correct horse battery"}).status_code == 200
        albums = client.get("/api/albums", params={"q": "Ultimate Bach"}).json()["items"]
        assert [
            (item["id"], item["artist"], item["album"], item["track_count"])
            for item in albums
        ] == [(album_id, "Johann Sebastian Bach", clean_album, 2)]
    finally:
        app_module.app.dependency_overrides.clear()
        restore_ai_settings(original_ai)
        conn.close()


def test_ai_recommendation_reports_missing_ai_configuration() -> None:
    conn = memory_db()
    original_ai = set_ai_settings(False)
    object.__setattr__(app_module.settings, "ai_api_url", "https://api.example.test/v1")
    object.__setattr__(app_module.settings, "ai_api_model", "example-model")

    def override_db():
        yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        client = TestClient(app_module.app)
        assert client.post("/api/auth/register", json={"username": "partial-ai", "password": "correct horse battery staple"}).status_code == 200

        recommendation = client.post("/api/ai/recommendations", json={})
        assert recommendation.status_code == 503
        assert "AI_API_KEY" in recommendation.json()["detail"]
    finally:
        restore_ai_settings(original_ai)
        app_module.app.dependency_overrides.clear()
        conn.close()


def test_mcp_can_set_preference_and_request_ai_recommendation(monkeypatch) -> None:
    conn = memory_db()
    movie_id = add_movie(conn, "MCP Preference", 2023, rating=8.3)
    original_ai = set_ai_settings(True)

    async def fake_request(messages: list[dict[str, str]]) -> dict[str, Any]:
        return {
            "media_id": movie_id,
            "title": "MCP Preference",
            "reason": "Good MCP pick.",
            "question": "Is this title ok?",
        }

    def override_db():
        yield conn

    monkeypatch.setattr(app_module, "request_ai_recommendation", fake_request)
    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        client = TestClient(app_module.app)
        assert client.post("/api/auth/register", json={"username": "mcp-user", "password": "correct horse battery staple"}).status_code == 200
        token = client.post("/api/tokens", json={"name": "MCP"}).json()["token"]
        headers = {"Authorization": f"Bearer {token}"}

        preference = client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "set_media_preference",
                    "arguments": {"media_id": movie_id, "rating": 10, "seen": True},
                },
            },
        ).json()
        assert preference["result"]["structuredContent"]["user_rating"] == 10
        assert preference["result"]["structuredContent"]["completed"] == 1

        recommendation = client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "ai_recommend_movie", "arguments": {"guidance": "surprise me"}},
            },
        ).json()
        assert recommendation["result"]["structuredContent"]["item"]["id"] == movie_id
        assert recommendation["result"]["structuredContent"]["reason"] == "Good MCP pick."
    finally:
        restore_ai_settings(original_ai)
        app_module.app.dependency_overrides.clear()
        conn.close()
