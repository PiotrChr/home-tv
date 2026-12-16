import shutil
import sqlite3
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from hometv import app as app_module
from hometv.account_recovery import _url as recovery_url
from hometv.config import Settings
from hometv.database import SCHEMA
from hometv.email_delivery import EmailDispatcher
from hometv.media import upsert_media
from hometv.subtitles import ass_to_vtt, subtitle_body


def _make_memory_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


def test_account_recovery_url_uses_ampersand_for_existing_query(tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path, public_url="https://tv.example.com")
    verify = recovery_url(settings, "/?verify-email=1", "abc123")
    reset = recovery_url(settings, "/?reset-password=1", "xyz789")
    assert verify == "https://tv.example.com/?verify-email=1&token=abc123"
    assert reset == "https://tv.example.com/?reset-password=1&token=xyz789"
    assert verify.count("?") == 1
    assert reset.count("?") == 1


def test_email_dispatcher_wake_interrupts_poll_wait(tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path)
    dispatcher = EmailDispatcher(settings)
    woke_at: list[float] = []

    def runner() -> None:
        dispatcher._wake.wait(timeout=5.0)
        woke_at.append(time.monotonic())

    import threading

    t = threading.Thread(target=runner)
    start = time.monotonic()
    t.start()
    time.sleep(0.05)
    dispatcher.wake()
    t.join(timeout=2.0)
    assert woke_at, "EmailDispatcher.wake() did not interrupt wait"
    assert (woke_at[0] - start) < 1.0


def test_ass_subtitle_converts_to_webvtt(tmp_path: Path) -> None:
    ass_sample = (
        "[Script Info]\n"
        "Title: Sample\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        "Dialogue: 0,0:00:01.20,0:00:04.55,Default,,0,0,0,,{\\an8\\i1}Hello\\NWorld!\n"
    )
    vtt = ass_to_vtt(ass_sample)
    assert vtt.startswith("WEBVTT")
    assert "00:00:01.200 --> 00:00:04.550" in vtt
    assert "Hello\nWorld!" in vtt
    assert "{\\an8" not in vtt

    ass_file = tmp_path / "sample.ass"
    ass_file.write_text(ass_sample, encoding="utf-8")
    body, media_type = subtitle_body(ass_file)
    assert media_type.startswith("text/vtt")
    assert body.startswith("WEBVTT")
    assert "Hello\nWorld!" in body


def test_missing_subtitle_file_returns_404_instead_of_500() -> None:
    conn = _make_memory_db()
    media_id = upsert_media(
        conn,
        {
            "path": "/movies/no-sub.mp4",
            "title": "No Sub",
            "sort_title": "no sub",
            "kind": "movie",
            "library": "Movies",
            "container": "mp4",
            "mime_type": "video/mp4",
            "size_bytes": 100,
            "source": "scan",
        },
    )
    cur = conn.execute(
        """
        INSERT INTO subtitles (media_id, language, label, format, path, source, created_at)
        VALUES (?, 'en', 'English', 'vtt', '/nonexistent/path/missing.vtt', 'local', ?)
        """,
        (media_id, datetime.now(timezone.utc).isoformat()),
    )
    subtitle_id = cur.lastrowid
    conn.commit()

    def override_db():
        yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        client = TestClient(app_module.app)
        client.post("/api/auth/register", json={"username": "subcheck", "password": "correct horse battery staple"})
        response = client.get(f"/api/subtitles/{subtitle_id}")
        assert response.status_code == 404
        assert "not found" in response.json()["detail"].lower()
    finally:
        app_module.app.dependency_overrides.clear()
        conn.close()


def test_selective_gzip_and_art_cache_control(tmp_path: Path) -> None:
    conn = _make_memory_db()
    art_file = tmp_path / "poster.svg"
    art_file.write_text('<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"></svg>', encoding="utf-8")
    media_id = upsert_media(
        conn,
        {
            "path": "/movies/art-test.mp4",
            "title": "Art Test",
            "sort_title": "art test",
            "kind": "movie",
            "library": "Movies",
            "container": "mp4",
            "mime_type": "video/mp4",
            "size_bytes": 100,
            "art_path": str(art_file),
            "source": "scan",
        },
    )
    conn.commit()

    def override_db():
        yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        client = TestClient(app_module.app)
        client.post("/api/auth/register", json={"username": "cachecheck", "password": "correct horse battery staple"})

        # Static CSS (>1 KB) should be gzip-compressed when requested.
        css_resp = client.get("/assets/styles.css", headers={"Accept-Encoding": "gzip"})
        assert css_resp.status_code == 200
        assert css_resp.headers.get("content-encoding") == "gzip"
        assert "Accept-Encoding" in css_resp.headers.get("vary", "")

        # Artwork endpoint sets browser caching headers.
        art_resp = client.get(f"/api/media/{media_id}/art?v=123")
        assert art_resp.status_code == 200
        assert "max-age=" in art_resp.headers.get("cache-control", "")
        assert "immutable" in art_resp.headers.get("cache-control", "")
    finally:
        app_module.app.dependency_overrides.clear()
        conn.close()


def test_enriched_dashboard_series_and_album_apis() -> None:
    conn = _make_memory_db()
    now = datetime.now(timezone.utc)
    old_ts = (now - timedelta(days=30)).isoformat()

    movie_id = upsert_media(
        conn,
        {
            "path": "/movies/blade-runner.mp4",
            "title": "Blade Runner",
            "sort_title": "blade runner",
            "kind": "movie",
            "library": "Movies",
            "container": "mp4",
            "mime_type": "video/mp4",
            "size_bytes": 5000,
            "year": 1982,
            "duration_seconds": 7020.0,
            "summary": "A blade runner must pursue and terminate four replicants.",
            "genres": ["Sci-Fi", "Thriller"],
            "directors": ["Ridley Scott"],
            "rating": 8.1,
            "source": "scan",
        },
    )
    conn.execute("UPDATE media SET added_at = ? WHERE id = ?", (old_ts, movie_id))

    ep1_id = upsert_media(
        conn,
        {
            "path": "/tv/Severance/S01E01.mp4",
            "title": "Good News About Hell",
            "sort_title": "severance s01e01",
            "kind": "tv",
            "library": "TV",
            "container": "mp4",
            "mime_type": "video/mp4",
            "size_bytes": 2000,
            "show_title": "Severance",
            "season_number": 1,
            "episode_number": 1,
            "episode_title": "Good News About Hell",
            "year": 2022,
            "duration_seconds": 3400.0,
            "summary": "Mark leads a team of severed office workers.",
            "genres": ["Drama", "Sci-Fi"],
            "rating": 8.7,
            "source": "scan",
        },
    )
    ep2_id = upsert_media(
        conn,
        {
            "path": "/tv/Severance/S01E02.mp4",
            "title": "Half Loop",
            "sort_title": "severance s01e02",
            "kind": "tv",
            "library": "TV",
            "container": "mp4",
            "mime_type": "video/mp4",
            "size_bytes": 2000,
            "show_title": "Severance",
            "season_number": 1,
            "episode_number": 2,
            "episode_title": "Half Loop",
            "year": 2022,
            "duration_seconds": 3300.0,
            "genres": ["Drama", "Sci-Fi"],
            "rating": 8.6,
            "source": "scan",
        },
    )
    upsert_media(
        conn,
        {
            "path": "/music/Daft Punk/Discovery/01 - One More Time.mp3",
            "title": "One More Time",
            "sort_title": "one more time",
            "kind": "music",
            "library": "Music",
            "container": "mp3",
            "mime_type": "audio/mpeg",
            "size_bytes": 800,
            "artist": "Daft Punk",
            "album": "Discovery",
            "track": 1,
            "year": 2001,
            "duration_seconds": 320.0,
            "genres": ["Electronic"],
            "source": "scan",
        },
    )
    conn.commit()

    def override_db():
        yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        client = TestClient(app_module.app)
        client.post("/api/auth/register", json={"username": "enriched", "password": "correct horse battery staple"})

        # Partially watch Blade Runner (25% done)
        client.put(
            f"/api/media/{movie_id}/progress",
            json={"position_seconds": 1755, "duration_seconds": 7020, "event": "pause", "completed": False},
        )
        # Complete Severance S01E01 -> should recommend S01E02 as up_next!
        client.put(
            f"/api/media/{ep1_id}/progress",
            json={"position_seconds": 3400, "duration_seconds": 3400, "event": "ended", "completed": True},
        )

        dash = client.get("/api/dashboard").json()
        assert dash["featured"], "Dashboard should return featured hero picks"
        assert dash["featured"][0]["id"] == movie_id
        assert dash["featured"][0]["hero_reason"] == "continue"
        assert dash["featured"][0]["progress_percent"] == pytest.approx(25.0, abs=0.5)
        assert dash["featured"][0]["remaining_seconds"] == pytest.approx(5265.0, abs=2.0)
        assert any(item["id"] == ep2_id and item.get("up_next") is True for item in dash["up_next"])
        assert any(item["id"] == movie_id for item in dash["recently_added"])
        assert any(show["show_title"] == "Severance" for show in dash["featured_series"])
        assert any(album["album"] == "Discovery" for album in dash["recent_albums"])

        series = client.get("/api/series/Severance").json()
        assert series["next_episode_id"] == ep2_id
        assert series["next_episode_code"] == "S01E02"
        assert series["watched_episode_count"] == 1
        assert series["summary"]
        assert "Sci-Fi" in series["genres"]
        assert series["first_year"] == 2022
        assert series["avg_rating"] == pytest.approx(8.65, abs=0.05)

        album = client.get("/api/albums/detail", params={"artist": "Daft Punk", "album": "Discovery"}).json()
        assert album["total_duration_seconds"] == pytest.approx(320.0, abs=1.0)
        assert "Electronic" in album["genres"]
    finally:
        app_module.app.dependency_overrides.clear()
        conn.close()


def test_app_js_passes_node_syntax_check() -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    js_path = Path(__file__).resolve().parents[1] / "hometv" / "static" / "app.js"
    result = subprocess.run([node, "--check", str(js_path)], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
