import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from hometv import app as app_module
from hometv.config import Settings
from hometv.conversion_jobs import claim_next_job, queue_job
from hometv.database import SCHEMA
from hometv.media import upsert_media
from hometv.transcode import HlsManager

from playback_harness import DummySettings


def test_subtitle_listing_exposes_playable_and_image_based_embedded_tracks() -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    media_id = upsert_media(
        conn,
        {
            "path": "/movies/embedded-subtitles.mkv",
            "title": "Embedded Subtitles",
            "sort_title": "embedded subtitles",
            "kind": "movie",
            "library": "Movies",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": 10,
            "subtitle_tracks": [
                {
                    "index": 0,
                    "stream_index": 3,
                    "codec": "ass",
                    "kind": "text",
                    "language": "eng",
                    "title": "Dialogue",
                    "default": True,
                },
                {
                    "index": 1,
                    "stream_index": 4,
                    "codec": "hdmv_pgs_subtitle",
                    "kind": "image",
                    "language": "pol",
                },
            ],
            "source": "scan",
        },
    )
    conn.commit()

    def override_db():
        yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        client = TestClient(app_module.app)
        client.post("/api/auth/register", json={"username": "embedded-subs", "password": "correct horse battery staple"})
        response = client.get(f"/api/media/{media_id}/subtitles")
        assert response.status_code == 200
        assert response.json()["items"] == []
        assert response.json()["embedded_items"] == [
            {
                "id": "embedded:0",
                "index": 0,
                "stream_index": 3,
                "codec": "ass",
                "format": "ass",
                "kind": "text",
                "language": "eng",
                "title": "Dialogue",
                "default": True,
                "source": "embedded",
                "embedded": True,
                "playable": True,
                "hls_track_index": 0,
            },
            {
                "id": "embedded:1",
                "index": 1,
                "stream_index": 4,
                "codec": "hdmv_pgs_subtitle",
                "format": "hdmv_pgs_subtitle",
                "kind": "image",
                "language": "pol",
                "source": "embedded",
                "embedded": True,
                "playable": False,
                "hls_track_index": None,
            },
        ]
    finally:
        app_module.app.dependency_overrides.clear()
        conn.close()


def test_hls_start_queues_background_package_without_running_ffmpeg_in_request(monkeypatch) -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    media_id = upsert_media(
        conn,
        {
            "path": "/movies/pending.mkv",
            "title": "Pending",
            "sort_title": "pending",
            "kind": "movie",
            "library": "Movies",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": 10,
            "audio_tracks": [{"index": 0, "codec": "aac", "language": "eng"}],
            "hls_status": "pending",
            "source": "scan",
        },
    )
    conn.commit()
    queued: list[tuple[list[int], str]] = []
    monkeypatch.setattr(app_module.hls, "current_version", lambda *_args: None)
    monkeypatch.setattr(
        app_module,
        "queue_playback_conversion_rows",
        lambda rows, source, **_kwargs: queued.append(([int(row["id"]) for row in rows], source)) or 1,
    )

    def override_db():
        yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        client = TestClient(app_module.app)
        client.post("/api/auth/register", json={"username": "hls-queue", "password": "correct horse battery staple"})
        response = client.post(f"/api/media/{media_id}/hls/start")
        assert response.status_code == 202
        assert response.json()["status"] == "processing"
        assert response.json()["manifest"] is None
        assert queued == [([media_id], "playback")]
    finally:
        app_module.app.dependency_overrides.clear()
        conn.close()


def test_playback_request_reprioritizes_title_already_queued_by_scan(monkeypatch) -> None:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    media_id = upsert_media(
        conn,
        {
            "path": "/movies/priority.mkv",
            "title": "Priority",
            "sort_title": "priority",
            "kind": "movie",
            "library": "Movies",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": 10,
            "hls_status": "pending",
            "source": "scan",
        },
    )
    row = conn.execute("SELECT * FROM media WHERE id = ?", (media_id,)).fetchone()
    assert row is not None

    class RecordingQueue:
        def __init__(self):
            self.items = []

        def put(self, item):
            self.items.append(item)

    recording_queue = RecordingQueue()
    monkeypatch.setattr(app_module, "PLAYBACK_CONVERSION_QUEUE", recording_queue)
    monkeypatch.setattr(app_module, "ensure_playback_conversion_workers", lambda: None)
    monkeypatch.setattr(app_module, "emit_backend_event", lambda *_args, **_kwargs: None)
    with app_module.PLAYBACK_CONVERSION_JOB_LOCK:
        app_module.PLAYBACK_CONVERSION_JOBS.clear()
        app_module.PLAYBACK_CONVERSION_QUEUE_TOKENS.clear()
        app_module.PLAYBACK_CONVERSION_QUEUE_PRIORITIES.clear()
        app_module.PLAYBACK_CONVERSION_PREEMPTIONS.clear()
    try:
        assert app_module.queue_playback_conversion_rows([row], source="scan") == 1
        scan_token = app_module.PLAYBACK_CONVERSION_QUEUE_TOKENS[media_id]
        assert app_module.queue_playback_conversion_rows([row], source="playback") == 1
        playback_token = app_module.PLAYBACK_CONVERSION_QUEUE_TOKENS[media_id]

        assert [item[0] for item in recording_queue.items] == [20, 0]
        assert playback_token != scan_token
        assert recording_queue.items[-1][-1] == playback_token
    finally:
        with app_module.PLAYBACK_CONVERSION_JOB_LOCK:
            app_module.PLAYBACK_CONVERSION_JOBS.clear()
            app_module.PLAYBACK_CONVERSION_QUEUE_TOKENS.clear()
            app_module.PLAYBACK_CONVERSION_QUEUE_PRIORITIES.clear()
            app_module.PLAYBACK_CONVERSION_PREEMPTIONS.clear()
        conn.close()


def test_playback_preempts_one_saturated_background_worker(monkeypatch) -> None:
    class QueueSettings:
        playback_conversion_workers = 2

    cancelled: list[int] = []
    monkeypatch.setattr(app_module, "settings", QueueSettings())
    monkeypatch.setattr(app_module.hls, "request_cancel", cancelled.append)
    with app_module.PLAYBACK_CONVERSION_JOB_LOCK:
        app_module.PLAYBACK_CONVERSION_JOBS.clear()
        app_module.PLAYBACK_CONVERSION_PREEMPTIONS.clear()
        app_module.PLAYBACK_CONVERSION_JOBS.update(
            {
                11: {"status": "running", "source": "scan", "updated_at": "2026-01-01T00:00:00Z"},
                12: {"status": "running", "source": "scan", "updated_at": "2026-01-01T00:00:01Z"},
                13: {"status": "queued", "source": "playback", "updated_at": "2026-01-01T00:00:02Z"},
            }
        )
    try:
        assert app_module.preempt_background_conversion_for_playback(13) == 11
        assert cancelled == [11]
        assert app_module.PLAYBACK_CONVERSION_PREEMPTIONS == {11}
        assert "Yielding" in app_module.PLAYBACK_CONVERSION_JOBS[11]["detail"]
    finally:
        with app_module.PLAYBACK_CONVERSION_JOB_LOCK:
            app_module.PLAYBACK_CONVERSION_JOBS.clear()
            app_module.PLAYBACK_CONVERSION_PREEMPTIONS.clear()


def test_hls_start_returns_one_master_for_every_audio_language(monkeypatch) -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    version = "v0123456789abcdef"
    media_id = upsert_media(
        conn,
        {
            "path": "/movies/ready.mkv",
            "title": "Ready",
            "sort_title": "ready",
            "kind": "movie",
            "library": "Movies",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": 10,
            "audio_tracks": [
                {"index": 0, "codec": "aac", "language": "eng"},
                {"index": 1, "codec": "aac", "language": "pol"},
            ],
            "hls_status": "ready",
            "hls_version": version,
            "source": "scan",
        },
    )
    conn.commit()
    monkeypatch.setattr(app_module.hls, "package_ready", lambda media_id_arg, version_arg=None: media_id_arg == media_id and version_arg == version)

    def override_db():
        yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        client = TestClient(app_module.app)
        client.post("/api/auth/register", json={"username": "hls-master", "password": "correct horse battery staple"})
        first = client.post(f"/api/media/{media_id}/hls/start", params={"audio_track": 0, "start_seconds": 120}).json()
        second = client.post(f"/api/media/{media_id}/hls/start", params={"audio_track": 1, "start_seconds": 240}).json()
        assert first["manifest"] == f"{version}/master.m3u8"
        assert second["manifest"] == first["manifest"]
        assert first["start_seconds"] == second["start_seconds"] == 0
    finally:
        app_module.app.dependency_overrides.clear()
        conn.close()


def test_hls_start_reconciles_failed_job_when_published_package_is_ready(monkeypatch) -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    version = "v0123456789abcdef"
    media_id = upsert_media(
        conn,
        {
            "path": "/movies/recovered.mkv",
            "title": "Recovered",
            "sort_title": "recovered",
            "kind": "movie",
            "library": "Movies",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": 10,
            "hls_status": "failed",
            "hls_version": version,
            "hls_error": "Permission denied",
            "source": "scan",
        },
    )
    queue_job(conn, media_id, priority=0, source="playback")
    conn.execute(
        "UPDATE playback_conversion_jobs SET status = 'error', error = 'Permission denied' WHERE media_id = ?",
        (media_id,),
    )
    conn.commit()
    monkeypatch.setattr(
        app_module.hls,
        "package_ready",
        lambda media_id_arg, version_arg=None: media_id_arg == media_id and version_arg == version,
    )
    with app_module.PLAYBACK_CONVERSION_JOB_LOCK:
        app_module.PLAYBACK_CONVERSION_JOBS[media_id] = {
            "media_id": media_id,
            "status": "error",
            "detail": "HLS packaging failed.",
            "error": "Permission denied",
        }

    def override_db():
        yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        client = TestClient(app_module.app)
        client.post("/api/auth/register", json={"username": "hls-recovery", "password": "correct horse battery staple"})
        response = client.post(f"/api/media/{media_id}/hls/start")

        assert response.status_code == 200
        assert response.json()["status"] == "ready"
        media = conn.execute(
            "SELECT hls_status, hls_version, hls_error FROM media WHERE id = ?",
            (media_id,),
        ).fetchone()
        assert tuple(media) == ("ready", version, None)
        job = conn.execute(
            "SELECT status, error FROM playback_conversion_jobs WHERE media_id = ?",
            (media_id,),
        ).fetchone()
        assert tuple(job) == ("ready", None)
        assert app_module.playback_conversion_job_for(media_id)["status"] == "ready"
    finally:
        with app_module.PLAYBACK_CONVERSION_JOB_LOCK:
            app_module.PLAYBACK_CONVERSION_JOBS.pop(media_id, None)
        app_module.app.dependency_overrides.clear()
        conn.close()


def test_hls_candidates_include_new_media_and_skip_published_or_duplicate(monkeypatch) -> None:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)

    def add(path: str, kind: str, version: str | None = None) -> int:
        return upsert_media(
            conn,
            {
                "path": path,
                "title": Path(path).stem,
                "sort_title": Path(path).stem,
                "kind": kind,
                "library": "Music" if kind == "music" else "Movies",
                "container": Path(path).suffix.lstrip("."),
                "mime_type": "audio/flac" if kind == "music" else "video/x-matroska",
                "size_bytes": 10,
                "hls_status": "ready" if version else "pending",
                "hls_version": version,
                "source": "scan",
            },
        )

    movie_id = add("/movies/pending.mkv", "movie")
    music_id = add("/music/pending.flac", "music")
    ready_id = add("/movies/ready.mkv", "movie", "v0123456789abcdef")
    stale_ready_id = add("/movies/stale-ready.mkv", "movie", "v1111111111111111")
    duplicate_id = add("/movies/duplicate.mkv", "movie")
    conn.execute("UPDATE media SET duplicate_of_id = ? WHERE id = ?", (movie_id, duplicate_id))
    conn.commit()
    monkeypatch.setattr(app_module.hls, "package_ready", lambda media_id, _version=None: media_id == ready_id)

    candidates = app_module.playback_conversion_candidate_rows(conn)

    assert {int(row["id"]) for row in candidates} == {movie_id, music_id}
    assert stale_ready_id not in {int(row["id"]) for row in candidates}
    conn.close()


def test_restart_recovery_resets_interrupted_packages_and_removes_stale_work(tmp_path: Path) -> None:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    media_ids: dict[str, int] = {}
    for status in ["pending", "probing", "processing", "validating", "ready", "failed"]:
        media_ids[status] = upsert_media(
            conn,
            {
                "path": f"/movies/{status}.mkv",
                "title": status.title(),
                "sort_title": status,
                "kind": "movie",
                "library": "Movies",
                "container": "mkv",
                "mime_type": "video/x-matroska",
                "size_bytes": 10,
                "hls_status": status,
                "hls_error": f"{status} error",
                "hls_version": "v0123456789abcdef" if status == "ready" else None,
                "source": "scan",
            },
        )
    conn.commit()
    transcode_dir = tmp_path / "transcodes"
    first_workspace = transcode_dir / ".processing" / "11-version-first"
    second_workspace = transcode_dir / ".processing" / "12-version-second"
    first_workspace.mkdir(parents=True)
    second_workspace.mkdir(parents=True)
    (first_workspace / "segment.ts").write_bytes(b"partial")

    result = app_module.recover_interrupted_playback_conversions(conn, transcode_dir)
    conn.commit()

    assert result == {"reset": 3, "removed": 2}
    assert not (transcode_dir / ".processing").exists()
    rows = conn.execute("SELECT id, hls_status, hls_error FROM media").fetchall()
    recovered = {row["id"]: (row["hls_status"], row["hls_error"]) for row in rows}
    for status in ["probing", "processing", "validating"]:
        assert recovered[media_ids[status]] == ("pending", None)
    for status in ["pending", "ready", "failed"]:
        assert recovered[media_ids[status]] == (status, f"{status} error")
    conn.close()


def test_restart_reconciles_atomically_published_package_metadata(tmp_path: Path, monkeypatch) -> None:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    media_id = upsert_media(
        conn,
        {
            "path": "/movies/published.mkv",
            "title": "Published",
            "sort_title": "published",
            "kind": "movie",
            "library": "Movies",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": 10,
            "source": "scan",
        },
    )
    missing_id = upsert_media(
        conn,
        {
            "path": "/movies/missing.mkv",
            "title": "Missing",
            "sort_title": "missing",
            "kind": "movie",
            "library": "Movies",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": 10,
            "source": "scan",
        },
    )
    stale_id = upsert_media(
        conn,
        {
            "path": "/movies/stale.mkv",
            "title": "Stale",
            "sort_title": "stale",
            "kind": "movie",
            "library": "Movies",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": 10,
            "source": "scan",
        },
    )
    ready_without_marker_id = upsert_media(
        conn,
        {
            "path": "/movies/ready-without-marker.mkv",
            "title": "Ready Without Marker",
            "sort_title": "ready without marker",
            "kind": "movie",
            "library": "Movies",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": 10,
            "source": "scan",
        },
    )
    version = "v0123456789abcdef"
    conn.execute(
        """
        UPDATE media
           SET hls_status = 'pending', hls_version = ?,
               playback_optimized_at = '2026-07-19T12:00:00+00:00'
         WHERE id IN (?, ?)
        """,
        (version, media_id, missing_id),
    )
    conn.execute(
        "UPDATE media SET hls_status = 'ready', hls_version = 'vffffffffffffffff' WHERE id = ?",
        (stale_id,),
    )
    conn.execute(
        "UPDATE media SET hls_status = 'ready', hls_version = ?, playback_optimized_at = NULL WHERE id = ?",
        (version, ready_without_marker_id),
    )
    queue_job(conn, ready_without_marker_id, priority=20, source="scan")
    conn.execute(
        "UPDATE playback_conversion_jobs SET status = 'error', error = 'stale failure' WHERE media_id = ?",
        (ready_without_marker_id,),
    )
    conn.commit()
    transcode_dir = tmp_path / "transcodes"
    package = transcode_dir / str(media_id) / version
    package.mkdir(parents=True)
    (package / "master.m3u8").write_text("#EXTM3U\n", encoding="utf-8")
    (transcode_dir / str(media_id) / "current.json").write_text(
        json.dumps({"version": version}) + "\n",
        encoding="utf-8",
    )
    stale_package = transcode_dir / str(stale_id) / version
    stale_package.mkdir(parents=True)
    (stale_package / "master.m3u8").write_text("#EXTM3U\n", encoding="utf-8")
    (transcode_dir / str(stale_id) / "current.json").write_text(
        json.dumps({"version": version}) + "\n",
        encoding="utf-8",
    )
    ready_without_marker_package = transcode_dir / str(ready_without_marker_id) / version
    ready_without_marker_package.mkdir(parents=True)
    (ready_without_marker_package / "master.m3u8").write_text("#EXTM3U\n", encoding="utf-8")
    (transcode_dir / str(ready_without_marker_id) / "current.json").write_text(
        json.dumps({"version": version}) + "\n",
        encoding="utf-8",
    )
    manager = HlsManager(DummySettings(transcode_dir))

    monkeypatch.setattr(app_module, "PLAYBACK_CONVERSION_JOBS", {
        ready_without_marker_id: {"media_id": ready_without_marker_id, "status": "queued"},
        media_id: {"media_id": media_id, "status": "running"},
        missing_id: {"media_id": missing_id, "status": "queued"},
    })
    monkeypatch.setattr(app_module, "PLAYBACK_CONVERSION_QUEUE_TOKENS", {ready_without_marker_id: "stale"})
    monkeypatch.setattr(app_module, "PLAYBACK_CONVERSION_QUEUE_PRIORITIES", {ready_without_marker_id: 20})

    reconciled = app_module.reconcile_published_playback_conversions(conn, manager)
    conn.commit()

    assert reconciled == 3
    rows = conn.execute(
        "SELECT id, hls_status, hls_version, playback_optimized_at FROM media ORDER BY id"
    ).fetchall()
    assert {row["id"]: (row["hls_status"], row["hls_version"]) for row in rows} == {
        media_id: ("ready", version),
        missing_id: ("pending", version),
        stale_id: ("ready", version),
        ready_without_marker_id: ("ready", version),
    }
    repaired_markers = {
        row["id"]: row["playback_optimized_at"]
        for row in rows
        if row["id"] in {media_id, stale_id, ready_without_marker_id}
    }
    assert all(repaired_markers.values())
    job = conn.execute(
        "SELECT status, error FROM playback_conversion_jobs WHERE media_id = ?",
        (ready_without_marker_id,),
    ).fetchone()
    assert tuple(job) == ("ready", None)
    assert app_module.playback_conversion_job_for(ready_without_marker_id) is None
    assert ready_without_marker_id not in app_module.PLAYBACK_CONVERSION_QUEUE_TOKENS
    assert ready_without_marker_id not in app_module.PLAYBACK_CONVERSION_QUEUE_PRIORITIES
    assert app_module.playback_conversion_job_for(media_id)["status"] == "running"
    assert app_module.playback_conversion_job_for(missing_id)["status"] == "queued"
    conn.close()


def test_remote_staging_cleanup_preserves_fresh_worker_copy(tmp_path: Path) -> None:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    media_id = upsert_media(
        conn,
        {
            "path": "/movies/active.mkv",
            "title": "Active",
            "sort_title": "active",
            "kind": "movie",
            "library": "Movies",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": 10,
            "source": "scan",
        },
    )
    queue_job(conn, media_id, priority=5, source="scan")
    conn.commit()
    claimed = claim_next_job(
        conn,
        worker_kind="remote",
        worker_id="mac",
        lease_seconds=120,
    )
    assert claimed

    remote_root = tmp_path / ".remote-processing"
    active_id = str(claimed["staging_id"])
    orphan_id = "a" * 40
    active_copy = remote_root / f".copying-{active_id}-{'b' * 32}"
    active_final = remote_root / active_id
    orphan_copy = remote_root / f".copying-{orphan_id}-{'c' * 32}"
    orphan_final = remote_root / orphan_id
    unrelated = remote_root / "keep-me"
    for path in (active_copy, active_final, orphan_copy, orphan_final, unrelated):
        path.mkdir(parents=True)

    removed = app_module.cleanup_orphaned_remote_staging(conn, remote_root)

    assert removed == 2
    assert active_copy.is_dir()
    assert active_final.is_dir()
    assert unrelated.is_dir()
    assert not orphan_copy.exists()
    assert not orphan_final.exists()
    conn.close()


def test_remote_staging_cleanup_rechecks_lease_before_removal(tmp_path: Path) -> None:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    media_id = upsert_media(
        conn,
        {
            "path": "/movies/racing.mkv",
            "title": "Racing",
            "sort_title": "racing",
            "kind": "movie",
            "library": "Movies",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": 10,
            "source": "scan",
        },
    )
    queue_job(conn, media_id, priority=5, source="scan")
    conn.commit()
    claimed = claim_next_job(
        conn,
        worker_kind="remote",
        worker_id="mac",
        lease_seconds=120,
    )
    assert claimed
    conn.execute(
        "UPDATE playback_conversion_jobs SET status = 'queued', lease_expires_at = NULL WHERE media_id = ?",
        (media_id,),
    )
    conn.commit()

    staging_id = str(claimed["staging_id"])
    copy_dir = tmp_path / ".remote-processing" / f".copying-{staging_id}-{'d' * 32}"
    copy_dir.mkdir(parents=True)

    class ActivatingConnection:
        activated = False

        def execute(self, sql: str, params=()):
            if not self.activated and "SELECT 1" in sql:
                self.activated = True
                conn.execute(
                    """
                    UPDATE playback_conversion_jobs
                       SET status = 'running', worker_kind = 'remote',
                           lease_expires_at = '2100-01-01T00:00:00+00:00'
                     WHERE media_id = ?
                    """,
                    (media_id,),
                )
                conn.commit()
            return conn.execute(sql, params)

    removed = app_module.cleanup_orphaned_remote_staging(
        ActivatingConnection(),  # type: ignore[arg-type]
        copy_dir.parent,
    )

    assert removed == 0
    assert copy_dir.is_dir()
    conn.close()


def test_remote_staging_cleanup_ignores_enumeration_failure() -> None:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)

    class UnreadableRemoteRoot:
        def exists(self) -> bool:
            return True

        def iterdir(self):
            raise OSError("share unavailable")

    assert (
        app_module.cleanup_orphaned_remote_staging(
            conn,
            UnreadableRemoteRoot(),  # type: ignore[arg-type]
        )
        == 0
    )
    conn.close()


def test_background_packager_builds_all_languages_in_one_package(monkeypatch) -> None:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    media_id = upsert_media(
        conn,
        {
            "path": "/movies/multi.mkv",
            "title": "Multi",
            "sort_title": "multi",
            "kind": "movie",
            "library": "Movies",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": 10,
            "source": "scan",
        },
    )
    conn.commit()
    row = conn.execute("SELECT * FROM media WHERE id = ?", (media_id,)).fetchone()
    probe = {"format": {"duration": "120"}, "streams": []}
    plan = {
        "source": {"duration_seconds": 120.0},
        "hls": {
            "video": {"width": 1280, "height": 720},
            "audio": [
                {"index": 0, "source_index": 1, "codec": "aac", "language": "eng", "channels": 2, "default": True},
                {"index": 1, "source_index": 2, "codec": "ac3", "language": "pol", "channels": 6, "default": False},
            ],
            "subtitles": [],
        },
        "warnings": [],
    }
    package_calls: list[dict] = []
    partial_states: list[dict] = []
    persisted: list[dict] = []
    monkeypatch.setattr(app_module.hls, "probe_source", lambda _source, **_kwargs: probe)
    monkeypatch.setattr(app_module.hls, "build_plan", lambda *_args, **_kwargs: plan)

    def fake_package(*args, **kwargs):
        package_calls.append(kwargs)
        kwargs["progress"]("video", 0, 3, 30.0, 120.0)
        partial_states.append(app_module.playback_conversion_job_for(media_id) or {})
        kwargs["progress"]("audio", 2, 3)
        return {"version": "v0123456789abcdef", "status": "ready"}

    monkeypatch.setattr(app_module.hls, "package", fake_package)
    monkeypatch.setattr(app_module, "_hls_subtitle_sources", lambda _media_id: [])
    monkeypatch.setattr(app_module, "_persist_hls_state", lambda _media_id, **updates: persisted.append(updates))

    app_module.optimize_playback_row(row)

    assert len(package_calls) == 1
    assert package_calls[0]["plan"]["hls"]["audio"][1]["language"] == "pol"
    assert partial_states[0]["stage"] == "video"
    assert partial_states[0]["track_current"] == 1
    assert partial_states[0]["track_total"] == 3
    assert partial_states[0]["percent"] == 25.0
    assert partial_states[0]["overall_percent"] == pytest.approx(8.333333, rel=0.001)
    assert partial_states[0]["seconds"] == 30.0
    assert "Encoding video rendition" in partial_states[0]["detail"]
    assert any(update.get("hls_status") == "ready" for update in persisted)
    assert app_module.playback_conversion_job_for(media_id)["status"] == "ready"
    conn.close()




def test_playback_conversion_eta_seconds_estimates_remaining_tracks() -> None:
    eta = app_module.playback_conversion_eta_seconds(
        track_started_at=100.0,
        now=130.0,
        expected_duration_seconds=300.0,
        converted_seconds=126.0,
        track_number=1,
        track_total=2,
    )

    assert eta == pytest.approx(112.857142, rel=0.001)


def test_series_playback_conversion_aggregate_includes_progress_and_eta() -> None:
    state = app_module.aggregate_playback_conversion_state(
        [
            {"playback_conversion": {"status": "ready"}},
            {
                "playback_conversion": {
                    "status": "running",
                    "track_current": 1,
                    "track_total": 2,
                    "percent": 50.0,
                    "eta_seconds": 120.0,
                }
            },
            {"playback_conversion": {"status": "queued"}},
        ]
    )

    assert state is not None
    assert state["status"] == "running"
    assert state["current"] == 1
    assert state["total"] == 3
    assert state["percent"] == pytest.approx(41.666666, rel=0.001)
    assert state["eta_seconds"] == 120.0
    assert "1/3" in state["detail"]


def test_series_playback_conversion_aggregate_prefers_overall_ffmpeg_progress() -> None:
    state = app_module.aggregate_playback_conversion_state(
        [
            {"playback_conversion": {"status": "ready"}},
            {
                "playback_conversion": {
                    "status": "running",
                    "track_current": 2,
                    "track_total": 2,
                    "percent": 50.0,
                    "overall_percent": 75.0,
                }
            },
        ]
    )

    assert state is not None
    assert state["percent"] == pytest.approx(87.5)


def test_current_playback_survives_pause_and_clears_on_stop() -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    media_id = upsert_media(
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
        client = TestClient(app_module.app)
        register = client.post(
            "/api/auth/register",
            json={"username": "playbackuser", "password": "correct horse battery staple"},
        )
        assert register.status_code == 200

        start = client.put(
            f"/api/media/{media_id}/progress",
            json={"position_seconds": 31, "duration_seconds": 120, "event": "start"},
        )
        assert start.status_code == 200

        current = client.get("/api/playback/current").json()["item"]
        assert current["id"] == media_id
        assert current["progress_seconds"] == 31
        assert current["playback_status"] == "active"

        pause = client.put(
            f"/api/media/{media_id}/progress",
            json={"position_seconds": 44, "duration_seconds": 120, "event": "pause"},
        )
        assert pause.status_code == 200
        paused = client.get("/api/dashboard").json()["current_playback"]
        assert paused["id"] == media_id
        assert paused["progress_seconds"] == 44
        assert paused["playback_status"] == "paused"

        stop = client.put(
            f"/api/media/{media_id}/progress",
            json={"position_seconds": 45, "duration_seconds": 120, "event": "stop"},
        )
        assert stop.status_code == 200
        assert client.get("/api/playback/current").json()["item"] is None

        dashboard = client.get("/api/dashboard").json()
        assert dashboard["now_playing"] is None
        assert dashboard["current_playback"] is None
        assert dashboard["resume_items"][0]["id"] == media_id
        assert dashboard["resume_items"][0]["progress_seconds"] == 45

        stored = client.get(f"/api/media/{media_id}/progress").json()
        assert stored["position_seconds"] == 45
        assert stored["completed"] == 0

        ended = client.put(
            f"/api/media/{media_id}/progress",
            json={"position_seconds": 120, "duration_seconds": 120, "event": "ended"},
        )
        assert ended.status_code == 200

        completed_dashboard = client.get("/api/dashboard").json()
        assert completed_dashboard["continue_watching"] == []
        assert completed_dashboard["resume_items"][0]["id"] == media_id
        assert completed_dashboard["resume_items"][0]["progress_completed"] == 1
    finally:
        app_module.app.dependency_overrides.clear()
        conn.close()


def test_series_detail_identifies_the_last_watched_episode() -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    episode_ids = []
    for episode_number in (1, 2):
        episode_ids.append(
            upsert_media(
                conn,
                {
                    "path": f"/tv/example/S01E{episode_number:02d}.mkv",
                    "title": f"Example Episode {episode_number}",
                    "sort_title": f"example episode {episode_number}",
                    "kind": "tv",
                    "library": "TV",
                    "container": "mkv",
                    "mime_type": "video/x-matroska",
                    "size_bytes": 10,
                    "show_title": "Example Series",
                    "season_number": 1,
                    "episode_number": episode_number,
                    "episode_title": f"Episode {episode_number}",
                    "source": "scan",
                },
            )
        )
    conn.commit()

    def override_db():
        yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        client = TestClient(app_module.app)
        client.post(
            "/api/auth/register",
            json={"username": "series-progress-user", "password": "correct horse battery staple"},
        )
        for media_id, position in zip(episode_ids, (120, 35), strict=True):
            response = client.put(
                f"/api/media/{media_id}/progress",
                json={"position_seconds": position, "duration_seconds": 120, "event": "pause"},
            )
            assert response.status_code == 200

        detail = client.get("/api/series/Example%20Series").json()
        episodes = detail["seasons"][0]["episodes"]
        assert detail["last_watched_episode_id"] == episode_ids[1]
        assert episodes[0]["progress_completed"] == 1
        assert episodes[1]["progress_seconds"] == 35
        assert episodes[1]["last_watched_at"] is not None
    finally:
        app_module.app.dependency_overrides.clear()
        conn.close()












def test_admin_can_poll_single_title_playback_conversion_status() -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    media_id = upsert_media(
        conn,
        {
            "path": "/movies/american-beauty.mkv",
            "title": "American Beauty",
            "sort_title": "american beauty",
            "kind": "movie",
            "library": "Movies",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": 10,
            "duration_seconds": 300.0,
            "audio_tracks": [{"index": 0, "codec": "ac3", "language": "eng"}],
            "playback_optimization_candidate": 1,
            "playback_optimization_reason": "AC3 audio may need browser-safe playback cache",
            "source": "scan",
        },
    )
    conn.commit()
    with app_module.PLAYBACK_CONVERSION_JOB_LOCK:
        app_module.PLAYBACK_CONVERSION_JOBS.clear()
    app_module.playback_conversion_job_update(
        media_id,
        status="running",
        title="American Beauty",
        detail="Converting audio track 1/1 · 42% · ETA 1m",
        current=0,
        total=1,
        track_current=1,
        track_total=1,
        percent=42.0,
        seconds=126.0,
        eta_seconds=60.0,
        audio_tracks=[0],
        error="",
    )

    def override_db():
        yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        client = TestClient(app_module.app)
        client.post("/api/auth/register", json={"username": "conversion-status-admin", "password": "correct horse battery staple"})

        body = client.get(f"/api/media/{media_id}/playback-conversion").json()

        assert body["media_id"] == media_id
        assert body["status"] == "running"
        assert body["track_current"] == 1
        assert body["track_total"] == 1
        assert body["percent"] == 42.0
        assert body["eta_seconds"] == 60.0
    finally:
        with app_module.PLAYBACK_CONVERSION_JOB_LOCK:
            app_module.PLAYBACK_CONVERSION_JOBS.clear()
        app_module.app.dependency_overrides.clear()
        conn.close()


@pytest.mark.parametrize("artwork", ["missing", "imported", "legacy", "package"])
def test_artwork_requests_only_serve_saved_files(tmp_path, monkeypatch, artwork) -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    media_id = upsert_media(conn, {
        "path": str(tmp_path / "unavailable-source.mkv"), "title": "Saved artwork",
        "sort_title": "saved artwork", "kind": "movie", "library": "Movies",
        "container": "mkv", "mime_type": "video/x-matroska", "size_bytes": 10,
        "source": "scan",
    })
    settings = Settings(data_dir=tmp_path / "data", generate_art=True)
    manager = HlsManager(settings)
    expected = b"saved image"
    if artwork == "imported":
        path = tmp_path / "poster.jpg"
        path.write_bytes(expected)
        conn.execute("UPDATE media SET art_path = ? WHERE id = ?", (str(path), media_id))
    elif artwork == "legacy":
        settings.art_dir.mkdir(parents=True)
        (settings.art_dir / f"{media_id}-thumb.jpg").write_bytes(expected)
    elif artwork == "package":
        version = "v" + "a" * 16
        package = manager.version_dir(media_id, version)
        package.mkdir(parents=True)
        (package / "thumbnail.jpg").write_bytes(expected)
        manager._publish_current(media_id, version)
    else:
        conn.execute("UPDATE media SET art_path = ? WHERE id = ?", (str(tmp_path / "missing.jpg"), media_id))
    conn.commit()
    changes_before = conn.total_changes
    monkeypatch.setattr(app_module, "settings", settings)
    monkeypatch.setattr(app_module, "hls", manager)

    def unexpected_subprocess(*args, **kwargs):
        raise AssertionError("Browsing artwork must never launch FFmpeg or FFprobe")

    monkeypatch.setattr("subprocess.run", unexpected_subprocess)
    monkeypatch.setattr("subprocess.Popen", unexpected_subprocess)

    def override_db():
        yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    app_module.app.dependency_overrides[app_module.current_user] = lambda: {"id": 1}
    try:
        response = TestClient(app_module.app).get(f"/api/media/{media_id}/art")
        assert response.status_code == (204 if artwork == "missing" else 200)
        if artwork != "missing":
            assert response.content == expected
            assert response.headers["content-type"] == "image/jpeg"
        assert conn.total_changes == changes_before
    finally:
        app_module.app.dependency_overrides.clear()
        conn.close()
