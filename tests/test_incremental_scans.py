import os
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from hometv import app as app_module
from hometv.config import Settings
from hometv.database import catalog_revision, connect, init_db
from hometv.media import MediaScanner, parse_media_file, repair_catalog_metadata, upsert_media


def video(path: Path, size: int = 30 * 1024 * 1024) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as handle:
        handle.truncate(size)
    return path


@pytest.fixture
def library(tmp_path, monkeypatch):
    settings = Settings(
        data_dir=tmp_path / "data", movies_dir=tmp_path / "movies",
        tv_dir=tmp_path / "tv", music_dir=tmp_path / "music",
        downloads_dir=tmp_path / "downloads", subtitles_dir=tmp_path / "subtitles",
        probe_on_scan=True, tvmaze_enabled=False, generate_art=False,
        ai_classification_enabled=False, auto_queue_playback_conversions=False,
    )
    init_db(settings)
    calls = []

    def probe(path):
        calls.append(path)
        stat = path.stat()
        return {
            "source_fingerprint": f"{stat.st_size}:{stat.st_mtime_ns}",
            "media_probe": {"format": {"duration": "300"}, "streams": []},
            "duration_seconds": 300, "width": 1920, "height": 1080,
            "audio_tracks": [{"index": 1, "codec": "aac", "language": "pol"}],
            "hls_status": "pending",
        }

    monkeypatch.setattr("hometv.media.probe_media", probe)
    with connect(settings.db_path) as conn:
        yield settings, conn, calls


def test_unchanged_scan_reuses_all_metadata_without_writes_or_probes(library):
    settings, conn, calls = library
    for n in range(12):
        video(settings.movies_dir / f"Movie {n}.mkv")
    scanner = MediaScanner(settings)
    assert scanner.scan(conn)["processed"] == 12
    conn.execute("UPDATE media SET title='Curated', summary='Keep me', label_dirty=0, "
                 "hls_status='ready', hls_version='v1234567890abcdef', playback_optimized_at='before'")
    conn.commit()
    before = [tuple(row) for row in conn.execute("SELECT * FROM media ORDER BY id")]
    revision = catalog_revision(conn)
    calls.clear()

    result = scanner.scan(conn)

    assert (result["processed"], result["unchanged"], result["media"]) == (0, 12, 12)
    assert calls == []
    assert [tuple(row) for row in conn.execute("SELECT * FROM media ORDER BY id")] == before
    assert catalog_revision(conn) == revision


@pytest.mark.parametrize("change", ["size", "mtime", "new"])
def test_normal_scan_probes_only_new_or_changed_file(library, change):
    settings, conn, calls = library
    path = video(settings.movies_dir / "Original.mkv")
    video(settings.movies_dir / "Unchanged.mkv")
    scanner = MediaScanner(settings)
    scanner.scan(conn)
    calls.clear()
    if change == "size":
        with path.open("r+b") as handle:
            handle.truncate(path.stat().st_size + 100)
    elif change == "mtime":
        stat = path.stat()
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
    else:
        path = video(settings.movies_dir / "New.mkv")

    result = scanner.scan(conn)

    assert result["processed"] == 1
    assert result["unchanged"] == (2 if change == "new" else 1)
    assert calls == [path]
    calls.clear()
    assert scanner.scan(conn)["processed"] == 0
    assert calls == []


def test_existing_probe_cache_is_reusable_without_a_scan_fingerprint(library):
    settings, conn, calls = library
    path = video(settings.movies_dir / "Existing.mkv")
    scanner = MediaScanner(settings)
    scanner.scan(conn)
    conn.execute("UPDATE media SET scan_fingerprint=NULL")
    conn.commit()
    calls.clear()
    assert scanner.scan(conn)["unchanged"] == 1
    assert calls == []


def test_full_rescan_refreshes_every_file(library):
    settings, conn, calls = library
    paths = {video(settings.movies_dir / f"Movie {n}.mkv") for n in range(3)}
    scanner = MediaScanner(settings)
    scanner.scan(conn)
    calls.clear()

    result = scanner.scan(conn, full=True)

    assert (result["processed"], result["unchanged"]) == (3, 0)
    assert set(calls) == paths


def test_stat_only_cache_does_not_prevent_probing_when_enabled(library):
    settings, conn, calls = library
    path = video(settings.movies_dir / "Movie.mkv")
    no_probe = MediaScanner(replace(settings, probe_on_scan=False))
    assert no_probe.scan(conn)["processed"] == 1
    assert no_probe.scan(conn)["unchanged"] == 1
    assert calls == []
    assert MediaScanner(settings).scan(conn)["processed"] == 1
    assert calls == [path]


@pytest.mark.parametrize("had_successful_probe", [False, True])
def test_failed_probe_is_retried_without_caching_a_false_success(library, monkeypatch, had_successful_probe):
    settings, conn, calls = library
    path = video(settings.movies_dir / "Movie.mkv")
    scanner = MediaScanner(settings)
    import hometv.media as media_module
    successful_probe = media_module.probe_media
    if had_successful_probe:
        scanner.scan(conn)
        stat = path.stat()
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
    monkeypatch.setattr(media_module, "probe_media", lambda _path: {})
    assert scanner.scan(conn)["processed"] == 1
    calls.clear()
    monkeypatch.setattr(media_module, "probe_media", successful_probe)
    assert scanner.scan(conn)["processed"] == 1
    assert calls == [path]


def test_failed_full_refresh_retries_even_with_an_older_valid_probe(library, monkeypatch):
    settings, conn, calls = library
    path = video(settings.movies_dir / "Movie.mkv")
    scanner = MediaScanner(settings)
    scanner.scan(conn)
    import hometv.media as media_module
    successful_probe = media_module.probe_media
    monkeypatch.setattr(media_module, "probe_media", lambda _path: {})
    assert scanner.scan(conn, full=True)["errors"] == 1
    monkeypatch.setattr(media_module, "probe_media", successful_probe)
    calls.clear()
    assert scanner.scan(conn)["processed"] == 1
    assert calls == [path]


def test_new_subtitles_are_discovered_without_reprocessing_media(library):
    settings, conn, calls = library
    path = video(settings.movies_dir / "Movie.mkv")
    scanner = MediaScanner(settings)
    scanner.scan(conn)
    media_id = conn.execute("SELECT id FROM media").fetchone()[0]
    calls.clear()
    path.with_suffix(".pl.srt").write_text("1\n00:00:01,000 --> 00:00:02,000\nCześć\n")
    managed = settings.managed_subtitles_dir / str(media_id) / "en.srt"
    managed.parent.mkdir(parents=True)
    managed.write_text("1\n00:00:01,000 --> 00:00:02,000\nHello\n")

    result = scanner.scan(conn)

    assert (result["processed"], result["unchanged"], result["subtitles"]) == (0, 1, 2)
    assert calls == []
    revision = catalog_revision(conn)
    scanner.scan(conn)
    assert catalog_revision(conn) == revision


def test_episode_lookup_only_visits_changed_shows(library, monkeypatch):
    settings, conn, calls = library
    settings = replace(settings, tvmaze_enabled=True)
    path = video(settings.tv_dir / "First Show S01E01.mkv")
    video(settings.tv_dir / "Second Show S01E01.mkv")
    lookups = []
    monkeypatch.setattr("hometv.media.fetch_tvmaze_episodes", lambda _s, show: lookups.append(show) or {})
    scanner = MediaScanner(settings)
    scanner.scan(conn)
    assert set(lookups) == {"First Show", "Second Show"}
    lookups.clear()
    scanner.scan(conn)
    assert lookups == []
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
    scanner.scan(conn)
    assert lookups == ["First Show"]


def test_missing_media_is_not_removed_when_library_is_unavailable(library):
    settings, conn, calls = library
    path = video(settings.movies_dir / "Movie.mkv")
    scanner = MediaScanner(settings)
    scanner.scan(conn)
    before = tuple(conn.execute("SELECT * FROM media").fetchone())
    path.unlink()
    settings.movies_dir.rmdir()
    calls.clear()
    scanner.scan(conn)
    assert tuple(conn.execute("SELECT * FROM media").fetchone()) == before
    assert calls == []


def test_stat_failure_retains_the_cached_media_and_reports_retry(library, monkeypatch):
    settings, conn, calls = library
    path = video(settings.movies_dir / "Movie.mkv")
    scanner = MediaScanner(settings)
    scanner.scan(conn)
    before = tuple(conn.execute("SELECT * FROM media").fetchone())
    original_stat = Path.stat

    def stat(candidate, *args, **kwargs):
        if candidate == path:
            raise PermissionError("unavailable media")
        return original_stat(candidate, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", stat)
    calls.clear()
    result = scanner.scan(conn)
    assert (result["errors"], result["processed"]) == (1, 0)
    assert tuple(conn.execute("SELECT * FROM media").fetchone()) == before
    assert calls == []


@pytest.mark.parametrize(("filename", "episode"), [
    ("26 - odc. 1 – Chrzest Polski. Wino, oliwa i post.mp4", 1),
    ("22 - odc. 5 – Kuchnia w czasach Kopernika.mp4", 5),
    ("01 - odc. 26 – Od Św. Marcina do Bożego Narodzenia.mp4", 26),
    ("odcinek 3 - Kuchnia krzyżacka.mp4", 3),
])
def test_polish_episode_number_comes_from_marker_not_reverse_sort_index(filename, episode):
    item = parse_media_file(Path("/movies/Historia kuchni polskiej") / filename, "Movies", "movie")
    assert (item["kind"], item["show_title"], item["season_number"], item["episode_number"]) == (
        "tv", "Historia Kuchni Polskiej", 1, episode,
    )
    assert "odc" not in item["title"]


def test_polish_episode_uses_explicit_season_and_requires_show_folder():
    item = parse_media_file(Path("/movies/Historia kuchni polskiej/Sezon 2/odc. 3 - Kuchnia.mp4"), "Movies", "movie")
    assert (item["show_title"], item["season_number"], item["episode_number"]) == ("Historia Kuchni Polskiej", 2, 3)
    assert parse_media_file(Path("/movies/odc. 3 - Kuchnia.mp4"), "Movies", "movie")["kind"] == "movie"


def test_cached_polish_episodes_are_repaired_without_probes_or_losing_playback(library):
    settings, conn, calls = library
    for n in range(1, 27):
        video(settings.movies_dir / "Historia kuchni polskiej" / f"{27-n:02d} - odc. {n} – Tytuł {n}.mp4")
    scanner = MediaScanner(settings)
    scanner.scan(conn)
    # Reproduce the old catalog while retaining its valid probe cache and IDs.
    conn.execute("UPDATE media SET kind='movie',show_title=NULL,season_number=NULL,episode_number=NULL,"
                 "episode_title=NULL,classification_source=NULL,title='Old movie title',hls_status='ready',"
                 "hls_version='v1234567890abcdef',playback_optimized_at='before'")
    conn.commit()
    identities = {row["path"]: row["id"] for row in conn.execute("SELECT path,id FROM media")}
    calls.clear()

    result = scanner.scan(conn)

    assert (result["processed"], result["unchanged"], result["repairs"]) == (0, 26, 26)
    assert calls == []
    for row in conn.execute("SELECT * FROM media"):
        assert row["id"] == identities[row["path"]]
        assert (row["kind"], row["show_title"], row["season_number"]) == ("tv", "Historia Kuchni Polskiej", 1)
        assert row["title"] == f"Tytuł {row['episode_number']}"
        assert (row["hls_status"], row["hls_version"], row["playback_optimized_at"]) == (
            "ready", "v1234567890abcdef", "before",
        )
    assert repair_catalog_metadata(conn, settings) == 0


def test_scan_api_defaults_to_incremental_and_allows_explicit_full(library, monkeypatch):
    settings, conn, calls = library
    modes = []

    def start(full=False):
        modes.append(full)
        return {"status": "running", "job_id": "test", "mode": "full" if full else "incremental"}

    monkeypatch.setattr(app_module, "start_scan_job", start)
    app_module.app.dependency_overrides[app_module.db] = lambda: conn
    try:
        client = TestClient(app_module.app)
        client.post("/api/auth/register", json={"username": "scan-user", "password": "correct horse battery staple"})
        assert client.post("/api/libraries/scan").json()["mode"] == "incremental"
        assert client.post("/api/libraries/scan?full=true").json()["mode"] == "full"
        assert modes == [False, True]
    finally:
        app_module.app.dependency_overrides.clear()


def test_staged_incremental_scan_publishes_only_changed_rows(library, monkeypatch):
    settings, conn, calls = library
    video(settings.movies_dir / "Existing.mkv")
    scanner = MediaScanner(settings)
    scanner.scan(conn)
    before = tuple(conn.execute("SELECT * FROM media").fetchone())
    video(settings.movies_dir / "New.mkv")
    monkeypatch.setattr(app_module, "settings", settings)
    monkeypatch.setattr(app_module, "scanner", scanner)
    monkeypatch.setattr(app_module, "reconcile_published_playback_conversions", lambda _conn: 0)
    monkeypatch.setattr(app_module, "playback_conversion_candidate_count", lambda: 0)
    with app_module.SCAN_JOB_LOCK:
        app_module.SCAN_JOBS["incremental-test"] = {"id": "incremental-test", "status": "queued"}
    try:
        calls.clear()
        app_module.run_scan_job("incremental-test")
        job = app_module.SCAN_JOBS["incremental-test"]
        assert job["status"] == "complete", job
        assert (job["result"]["processed"], job["result"]["unchanged"], job["result"]["published"]) == (1, 1, 1)
        assert tuple(conn.execute("SELECT * FROM media WHERE path LIKE '%Existing.mkv'").fetchone()) == before
        calls.clear()
        revision = catalog_revision(conn)
        app_module.run_scan_job("incremental-test")
        assert app_module.SCAN_JOBS["incremental-test"]["result"]["published"] == 0
        assert catalog_revision(conn) == revision
        assert calls == []
        subtitle = settings.movies_dir / "Existing.pl.srt"
        subtitle.write_text("1\n00:00:01,000 --> 00:00:02,000\nCześć\n")
        app_module.run_scan_job("incremental-test")
        assert app_module.SCAN_JOBS["incremental-test"]["result"]["published"] == 0
        assert conn.execute("SELECT path FROM subtitles").fetchone()[0] == str(subtitle)
        assert calls == []
        app_module.run_scan_job("incremental-test", full=True)
        result = app_module.SCAN_JOBS["incremental-test"]["result"]
        assert (result["mode"], result["processed"], result["published"]) == ("full", 2, 2)
        assert len(calls) == 2
    finally:
        with app_module.SCAN_JOB_LOCK:
            app_module.SCAN_JOBS.pop("incremental-test", None)


def test_delta_publish_keeps_concurrent_edits_to_unchanged_media(library, monkeypatch):
    settings, conn, calls = library
    video(settings.movies_dir / "Movie.mkv")
    MediaScanner(settings).scan(conn)
    monkeypatch.setattr(app_module, "settings", settings)
    started_at = app_module.utcnow()
    stage_path = app_module.create_scan_stage_db()
    try:
        conn.execute("UPDATE media SET title='Edited during scan', summary='New summary', label_dirty=0")
        conn.commit()
        result = app_module.publish_staged_catalog(stage_path, set(), started_at, changed_paths=set())
        assert result["published"] == 0
        assert tuple(conn.execute("SELECT title, summary FROM media").fetchone()) == ("Edited during scan", "New summary")
    finally:
        stage_path.unlink()
