from __future__ import annotations

import os
import sqlite3
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from hometv import app as app_module
from hometv import classification, publication_queue
from hometv.config import Settings
from hometv.database import SCHEMA, connect, init_db
from hometv.media import (
    MediaScanner,
    VIDEO_EXTENSIONS,
    mark_duplicate_media,
    parse_media_file,
    repair_catalog_metadata,
    upsert_media,
)
from hometv.worker_protocol import ensure_volume_identity


def make_video(path: Path, size: int = 60 * 1024 * 1024) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as handle:
        handle.truncate(size)
    return path


def make_settings(tmp_path: Path, **overrides) -> Settings:
    defaults = dict(
        data_dir=tmp_path / "data",
        movies_dir=tmp_path / "movies",
        tv_dir=tmp_path / "tv",
        music_dir=tmp_path / "music",
        downloads_dir=tmp_path / "downloads",
        subtitles_dir=tmp_path / "subtitles",
        transcode_root=tmp_path / "transcodes",
        probe_on_scan=False,
        tvmaze_enabled=False,
        generate_art=False,
        ai_classification_enabled=False,
        auto_queue_playback_conversions=False,
    )
    defaults.update(overrides)
    return Settings(**defaults)


def test_mts_extension_is_supported_and_cataloged(tmp_path: Path) -> None:
    assert ".mts" in VIDEO_EXTENSIONS
    settings = make_settings(tmp_path)
    init_db(settings)
    path = make_video(settings.downloads_dir / "Vabank II (1984).mkv.mts")
    with connect(settings.db_path) as conn:
        result = MediaScanner(settings).scan(conn)
        assert result["media"] == 1
        row = conn.execute("SELECT path, title, year, container FROM media").fetchone()
        assert row["path"] == str(path)
        assert row["title"] == "Vabank II"
        assert row["year"] == 1984
        assert row["container"] == "mts"


def test_hidden_directories_skipped_and_pruned(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    init_db(settings)
    visible = make_video(settings.downloads_dir / "movies" / "Arrival (2016)" / "Arrival.2016.mkv")
    hidden = make_video(settings.downloads_dir / ".migration-import-overlaps" / "Hidden (2016)" / "Hidden.2016.mkv")
    recycle = make_video(settings.downloads_dir / "#recycle" / "Deleted (2016).mkv")
    with connect(settings.db_path) as conn:
        # Simulate pre-existing bad row inside a hidden directory.
        upsert_media(conn, parse_media_file(hidden, "Downloads", "download"))
        conn.commit()
        result = MediaScanner(settings).scan(conn)
        assert result["pruned"] >= 1
        rows = conn.execute("SELECT path, kind FROM media").fetchall()
        assert [(r["path"], r["kind"]) for r in rows] == [(str(visible), "movie")]
        assert str(recycle) not in {r["path"] for r in rows}


def test_download_category_folders_classified_individually_and_movies_kind(tmp_path: Path, monkeypatch) -> None:
    settings = make_settings(
        tmp_path,
        ai_api_url="https://ai.example.test/v1",
        ai_api_key="test-key",
        ai_api_model="test-model",
        ai_classification_enabled=True,
    )
    init_db(settings)
    first = make_video(settings.downloads_dir / "filmweb-backlog" / "Release A" / "movie_a.mkv")
    second = make_video(settings.downloads_dir / "filmweb-backlog" / "Release B" / "movie_b.mkv")
    flat = make_video(settings.downloads_dir / "filmweb-backlog" / "Standalone.2013.mkv")
    movie_cat = make_video(settings.downloads_dir / "movies" / "You.Can.See.Everything.2026" / "film.mp4")

    with connect(settings.db_path) as conn:
        # Insert as legacy 'video' rows so classification runs on them.
        for p in (first, second, flat):
            item = parse_media_file(p, "Downloads", "download")
            item["kind"] = "video"
            upsert_media(conn, item)
        # Also verify repair promotes legacy video rows inside /downloads/movies.
        legacy_movie = parse_media_file(movie_cat, "Downloads", "download")
        legacy_movie["kind"] = "video"
        upsert_media(conn, legacy_movie)
        conn.commit()

        seen_folders: list[str] = []

        def fake_request(_settings, context, _timeout):
            seen_folders.append(context["folder"])
            assert context["folder"] != "filmweb-backlog"
            return {"kind": "unknown", "confidence": 0.1, "rules": []}

        monkeypatch.setattr(classification, "request_classification", fake_request)
        classification.classify_downloads(conn, settings)
        assert set(seen_folders) == {"Release A", "Release B", "Standalone.2013.mkv", "You.Can.See.Everything.2026"}

        repaired = repair_catalog_metadata(conn, settings)
        assert repaired >= 1
        movie_row = conn.execute("SELECT kind FROM media WHERE path = ?", (str(movie_cat),)).fetchone()
        assert movie_row["kind"] == "movie"


def test_missing_files_pruned_and_moved_files_rebound_preserving_id(tmp_path: Path, monkeypatch) -> None:
    settings = make_settings(tmp_path)
    init_db(settings)
    kept = make_video(settings.downloads_dir / "movies" / "Kept (2020)" / "Kept.2020.mkv")
    deleted = make_video(settings.downloads_dir / "Deleted (2019).mkv")
    track = settings.downloads_dir / "Artist" / "01 - Track.flac"
    track.parent.mkdir(parents=True, exist_ok=True)
    track.write_bytes(b"fLaC" + b"\x00" * 4096)

    with connect(settings.db_path) as conn:
        MediaScanner(settings).scan(conn)
        track_row = conn.execute("SELECT id, path FROM media WHERE path = ?", (str(track),)).fetchone()
        track_id = int(track_row["id"])
        conn.execute(
            "UPDATE media SET hls_status = 'ready', hls_version = 'vabcdef0123456789' WHERE id = ?",
            (track_id,),
        )
        conn.commit()

        # Delete one file, move the music file into /downloads/music/ preserving mtime.
        deleted.unlink()
        moved = settings.downloads_dir / "music" / "Artist" / "01 - Track.flac"
        moved.parent.mkdir(parents=True, exist_ok=True)
        st = track.stat()
        track.rename(moved)
        os.utime(moved, ns=(st.st_atime_ns, st.st_mtime_ns))

        monkeypatch.setattr(app_module, "settings", settings)
        monkeypatch.setattr(app_module, "scanner", MediaScanner(settings))
        monkeypatch.setattr(app_module, "reconcile_published_playback_conversions", lambda _conn: 0)
        monkeypatch.setattr(app_module, "playback_conversion_candidate_count", lambda: 0)
        with app_module.SCAN_JOB_LOCK:
            app_module.SCAN_JOBS["move-prune-test"] = {"id": "move-prune-test", "status": "queued"}
        try:
            app_module.run_scan_job("move-prune-test")
            job = app_module.SCAN_JOBS["move-prune-test"]
            assert job["status"] == "complete", job
        finally:
            with app_module.SCAN_JOB_LOCK:
                app_module.SCAN_JOBS.pop("move-prune-test", None)

        rows = {r["path"]: r for r in conn.execute("SELECT id, path, hls_status, hls_version FROM media")}
        assert str(deleted) not in rows
        assert str(kept) in rows
        assert str(moved) in rows
        assert int(rows[str(moved)]["id"]) == track_id
        assert rows[str(moved)]["hls_status"] == "ready"
        assert rows[str(moved)]["hls_version"] == "vabcdef0123456789"
        # No leaked stage sqlite/wal/shm files remain.
        assert list(settings.data_dir.glob("home-tv-scan-*.sqlite*")) == []


def test_identical_file_deduplication_catches_mismatched_titles_and_null_years(tmp_path: Path) -> None:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)

    m1 = make_video(tmp_path / "movies" / "Testosteron (2007)" / "Testosteron.2007.PL.avi", size=60 * 1024 * 1024)
    d1 = make_video(tmp_path / "downloads" / "filmweb-backlog" / "Testosteron" / "Testosteron.2007.PL.avi", size=60 * 1024 * 1024)
    m2 = make_video(tmp_path / "movies" / "Kontroll (2003)" / "custom bluray.mkv", size=70 * 1024 * 1024)
    d2 = make_video(tmp_path / "downloads" / "Kontroll" / "custom bluray.mkv", size=70 * 1024 * 1024)

    id_m1 = upsert_media(conn, {
        **parse_media_file(m1, "Movies", "movie"),
        "title": "Testosteron (2007) - Ripped by ELiTE",
        "sort_title": "testosteron (2007) - ripped by elite",
        "year": 2007,
        "hls_status": "ready",
        "hls_version": "v1111111111111111",
    })
    id_d1 = upsert_media(conn, {
        **parse_media_file(d1, "Downloads", "download"),
        "kind": "movie",
        "title": "Testosteron",
        "sort_title": "testosteron",
        "year": 2007,
    })
    id_m2 = upsert_media(conn, {
        **parse_media_file(m2, "Movies", "movie"),
        "title": "custom",
        "sort_title": "custom",
        "year": None,
        "hls_status": "ready",
        "hls_version": "v2222222222222222",
    })
    id_d2 = upsert_media(conn, {
        **parse_media_file(d2, "Downloads", "download"),
        "title": "custom",
        "sort_title": "custom",
        "year": None,
    })
    conn.commit()

    marked = mark_duplicate_media(conn)
    assert marked == 2
    rows = {int(r["id"]): r["duplicate_of_id"] for r in conn.execute("SELECT id, duplicate_of_id FROM media")}
    assert rows[id_m1] is None
    assert rows[id_d1] == id_m1
    assert rows[id_m2] is None
    assert rows[id_d2] == id_m2


def test_publication_admission_status_and_health_surface_low_space(tmp_path: Path, monkeypatch) -> None:
    ssd_root = tmp_path / "publication-ssd"
    ssd_root.mkdir()
    ensure_volume_identity(ssd_root)
    settings = make_settings(
        tmp_path,
        publication_staging_root=ssd_root,
        publication_min_free_gb=100,
        publication_reserve_gb=64,
    )
    init_db(settings)

    monkeypatch.setattr(
        publication_queue.shutil,
        "disk_usage",
        lambda _p: publication_queue.shutil._ntuple_diskusage(1000 * publication_queue.GIB, 940 * publication_queue.GIB, 60 * publication_queue.GIB),
    )
    monkeypatch.setattr(app_module, "settings", settings)
    with connect(settings.db_path) as conn:
        status = publication_queue.admission_status(settings, conn)
        assert status["available"] is False
        assert status["reason"] == "insufficient_free_space"
        assert status["required_free_bytes"] == 164 * publication_queue.GIB

        health = app_module.app_health_snapshot(conn)
        workers_section = next(sec for sec in health["sections"] if sec["id"] == "workers")
        checks = {item["name"]: item for item in workers_section["items"]}
        assert "SSD publication queue" in checks
        assert checks["SSD publication queue"]["status"] == "warning"
        assert "60.0 GiB free" in checks["SSD publication queue"]["detail"]


def test_cleanup_orphaned_scan_stage_files_removes_wal_and_shm(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    keep = data_dir / "home-tv.sqlite"
    keep.write_text("live")
    leaks = [
        data_dir / "home-tv-scan-abc123.sqlite",
        data_dir / "home-tv-scan-abc123.sqlite-wal",
        data_dir / "home-tv-scan-abc123.sqlite-shm",
    ]
    for p in leaks:
        p.write_text("stale")
    removed = app_module.cleanup_orphaned_scan_stage_files(data_dir)
    assert removed == 3
    assert keep.exists()
    assert all(not p.exists() for p in leaks)


def test_scan_request_watcher_debounces_and_triggers_incremental_scan(tmp_path: Path, monkeypatch) -> None:
    req = tmp_path / "downloads" / ".home-tv-scan-request"
    req.parent.mkdir(parents=True)
    settings = make_settings(
        tmp_path,
        scan_request_file=req,
        scan_request_debounce_seconds=0,
        scan_request_poll_seconds=1,
    )
    triggered: list[bool] = []
    done = threading.Event()

    def fake_start(full: bool = False):
        triggered.append(full)
        done.set()
        return {"status": "running", "job_id": "auto-1", "mode": "incremental"}

    monkeypatch.setattr(app_module, "settings", settings)
    monkeypatch.setattr(app_module, "start_scan_job", fake_start)
    stop = threading.Event()
    worker = threading.Thread(target=app_module.scan_request_watcher, args=(stop,), daemon=True)
    worker.start()
    try:
        time.sleep(0.05)
        req.write_text(str(time.time_ns()) + "\n")
        assert done.wait(timeout=3.0)
        assert triggered == [False]
    finally:
        stop.set()
        worker.join(timeout=3.0)
