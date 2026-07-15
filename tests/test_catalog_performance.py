from __future__ import annotations

import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

import hometv.app as app_module
from hometv.config import Settings
from hometv.database import SCHEMA, catalog_revision, connect, init_db
from hometv.media import upsert_media


def memory_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


def add_media(conn: sqlite3.Connection, title: str, *, kind: str = "movie", **values: object) -> int:
    extension = "flac" if kind == "music" else "mkv"
    payload = {
        "path": f"/{kind}/{title}.{extension}",
        "title": title,
        "sort_title": title.lower(),
        "kind": kind,
        "library": "Music" if kind == "music" else "TV" if kind == "tv" else "Movies",
        "container": extension,
        "mime_type": "audio/flac" if kind == "music" else "video/x-matroska",
        "size_bytes": 100,
        "source": "scan",
        **values,
    }
    return upsert_media(conn, payload)


def client_for(conn: sqlite3.Connection, username: str = "catalog-user") -> TestClient:
    def override_db():
        yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    client = TestClient(app_module.app)
    response = client.post(
        "/api/auth/register",
        json={"username": username, "password": "correct horse battery staple"},
    )
    assert response.status_code == 200
    return client


def test_catalog_revision_tracks_catalog_but_not_user_progress() -> None:
    conn = memory_db()
    try:
        initial = catalog_revision(conn)
        media_id = add_media(conn, "Revision Movie")
        after_insert = catalog_revision(conn)
        assert after_insert > initial

        conn.execute("UPDATE media SET title = ? WHERE id = ?", ("Revised Movie", media_id))
        after_update = catalog_revision(conn)
        assert after_update > after_insert

        now = "2026-07-15T12:00:00+00:00"
        user_id = conn.execute(
            "INSERT INTO users (username, password_hash, role, created_at) VALUES (?, ?, 'user', ?)",
            ("progress-user", "hash", now),
        ).lastrowid
        conn.execute(
            """
            INSERT INTO user_media_progress (
              user_id, media_id, position_seconds, completed, play_count,
              first_started_at, last_watched_at, updated_at
            ) VALUES (?, ?, 42, 0, 1, ?, ?, ?)
            """,
            (user_id, media_id, now, now, now),
        )
        assert catalog_revision(conn) == after_update
    finally:
        conn.close()


def test_media_page_is_slim_cached_and_invalidates_on_revision() -> None:
    conn = memory_db()
    media_id = add_media(
        conn,
        "Large Metadata Movie",
        summary="sentinel-summary-should-not-be-in-list",
        media_probe={"sentinel": "x" * 10000},
        processing_plan={"sentinel": "y" * 10000},
    )
    conn.commit()
    client = client_for(conn)
    statements: list[str] = []
    conn.set_trace_callback(statements.append)
    try:
        first = client.get("/api/media", params={"kind": "movie", "limit": 60}).json()
        item = first["items"][0]
        assert item["id"] == media_id
        assert "path" not in item
        assert "summary" not in item
        assert "media_probe" not in item
        assert "processing_plan" not in item

        statements.clear()
        second = client.get("/api/media", params={"kind": "movie", "limit": 60}).json()
        assert second["items"][0]["title"] == "Large Metadata Movie"
        assert not any("FROM media" in statement for statement in statements)

        conn.execute("UPDATE media SET title = ?, sort_title = ? WHERE id = ?", ("Changed Movie", "changed movie", media_id))
        conn.commit()
        changed = client.get("/api/media", params={"kind": "movie", "limit": 60}).json()
        assert changed["catalog_revision"] > first["catalog_revision"]
        assert changed["items"][0]["title"] == "Changed Movie"
    finally:
        conn.set_trace_callback(None)
        app_module.app.dependency_overrides.clear()
        conn.close()


def test_cached_media_page_keeps_user_progress_fresh() -> None:
    conn = memory_db()
    media_id = add_media(conn, "Progress Movie", duration_seconds=100)
    conn.commit()
    client = client_for(conn, "fresh-progress-user")
    try:
        first = client.get("/api/media", params={"kind": "movie"}).json()
        revision = first["catalog_revision"]
        user_id = conn.execute("SELECT id FROM users WHERE username = 'fresh-progress-user'").fetchone()["id"]
        now = "2026-07-15T12:00:00+00:00"
        conn.execute(
            """
            INSERT INTO user_media_progress (
              user_id, media_id, position_seconds, duration_seconds, completed, play_count,
              first_started_at, last_watched_at, updated_at
            ) VALUES (?, ?, 25, 100, 0, 1, ?, ?, ?)
            """,
            (user_id, media_id, now, now, now),
        )
        conn.commit()

        second = client.get("/api/media", params={"kind": "movie"}).json()
        assert second["catalog_revision"] == revision
        assert second["items"][0]["progress_seconds"] == 25
    finally:
        app_module.app.dependency_overrides.clear()
        conn.close()


def test_series_summary_does_not_validate_hls_packages(monkeypatch) -> None:
    conn = memory_db()
    for episode in range(1, 4):
        add_media(
            conn,
            f"Episode {episode}",
            kind="tv",
            show_title="Fast Series",
            season_number=1,
            episode_number=episode,
            playback_optimization_candidate=1,
            playback_optimized_at="2026-07-15T12:00:00+00:00",
            hls_status="ready",
            hls_version="v2",
        )
    conn.commit()
    monkeypatch.setattr(
        app_module,
        "playback_conversion_ready",
        lambda _item: (_ for _ in ()).throw(AssertionError("HLS package validation ran during a summary read")),
    )
    client = client_for(conn, "series-summary-user")
    try:
        response = client.get("/api/series")
        assert response.status_code == 200
        series = response.json()["items"][0]
        assert series["episode_count"] == 3
        assert series["playback_conversion"]["status"] == "ready"

        detail = client.get("/api/series/Fast%20Series")
        assert detail.status_code == 200
        assert detail.json()["episode_count"] == 3
    finally:
        app_module.app.dependency_overrides.clear()
        conn.close()


def test_catalog_indexes_match_default_movie_query(tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path / "data")
    init_db(settings)
    with connect(settings.db_path) as conn:
        add_media(conn, "Beta")
        add_media(conn, "Alpha")
        for show in range(12):
            for episode in range(1, 5):
                add_media(
                    conn,
                    f"Show {show} Episode {episode}",
                    kind="tv",
                    show_title=f"Show {show}",
                    season_number=1,
                    episode_number=episode,
                )
        conn.execute("ANALYZE")
        indexes = {row["name"] for row in conn.execute("PRAGMA index_list('media')")}
        assert "idx_media_movies_title_visible" in indexes
        assert "idx_media_tv_show_episode_visible" in indexes
        plan = conn.execute(
            """
            EXPLAIN QUERY PLAN
            SELECT id, title
              FROM media
             WHERE duplicate_of_id IS NULL
               AND kind IN ('movie', 'video')
             ORDER BY sort_title COLLATE NOCASE ASC,
                      COALESCE(year, 0) ASC,
                      title COLLATE NOCASE ASC,
                      id ASC
             LIMIT 60 OFFSET 0
            """
        ).fetchall()
        detail = " | ".join(str(row["detail"]) for row in plan)
        assert "idx_media_movies_title_visible" in detail
        assert "TEMP B-TREE" not in detail

        series_plan = conn.execute(
            """
            EXPLAIN QUERY PLAN
            SELECT show_title,
                   COUNT(*) AS episode_count,
                   COUNT(DISTINCT COALESCE(season_number, 0)) AS season_count
              FROM media
             WHERE kind = 'tv'
               AND duplicate_of_id IS NULL
               AND show_title IS NOT NULL
               AND show_title != ''
             GROUP BY show_title
             ORDER BY show_title COLLATE NOCASE
             LIMIT 60 OFFSET 0
            """
        ).fetchall()
        series_detail = " | ".join(str(row["detail"]) for row in series_plan)
        assert "idx_media_tv_show_episode_visible" in series_detail
        assert "TEMP B-TREE FOR GROUP BY" not in series_detail
