from __future__ import annotations

import os
import shutil
import signal
import sqlite3
import threading
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from hometv import app as app_module
from hometv import worker as worker_module
from hometv.config import Settings
from hometv.conversion_jobs import (
    begin_finalization_job,
    claim_next_job,
    fail_job,
    get_job,
    heartbeat_job,
    queue_job,
    release_job,
    requeue_expired_jobs,
)
from hometv.database import SCHEMA
from hometv.media import upsert_media
from hometv.transcode import HLS_PACKAGE_FORMAT_VERSION, HlsManager
from hometv.worker import (
    DrainSignalHandler,
    RemoteConversionWorker,
    build_parser,
    canonicalize_plan,
    default_path_mappings,
    main as worker_main,
    map_server_path,
    parse_path_mapping,
    resolve_mapped_file,
    load_worker_id,
)
from hometv.worker_protocol import WORKER_PROTOCOL_VERSION, ensure_volume_identity
from tests.playback_harness import make_problem_video


class SelectedRows:
    def __init__(self, rows: list[sqlite3.Row]) -> None:
        self.rows = rows

    def fetchall(self) -> list[sqlite3.Row]:
        return self.rows


class RaceConnection(sqlite3.Connection):
    requeue_race: str | None = None

    def execute(self, sql, parameters=()):  # type: ignore[no-untyped-def]
        cursor = super().execute(sql, parameters)
        if self.requeue_race and "SELECT *" in sql and "lease_expires_at <= ?" in sql:
            rows = cursor.fetchall()
            race = self.requeue_race
            self.requeue_race = None
            if race == "complete":
                super().execute(
                    """
                    UPDATE playback_conversion_jobs
                       SET status = 'ready', lease_expires_at = NULL, lease_token_hash = NULL
                    """
                )
            elif race == "renew":
                super().execute(
                    "UPDATE playback_conversion_jobs SET lease_expires_at = '2100-01-01T00:00:00+00:00'"
                )
            return SelectedRows(rows)
        return cursor


class CommitTrackingConnection(sqlite3.Connection):
    tracked_media_id: int | None = None
    commit_snapshots: list[tuple[str, str]]

    def commit(self) -> None:
        if self.tracked_media_id is not None:
            row = self.execute(
                """
                SELECT media.hls_status, job.status
                  FROM media
                  JOIN playback_conversion_jobs job ON job.media_id = media.id
                 WHERE media.id = ?
                """,
                (self.tracked_media_id,),
            ).fetchone()
            if row:
                self.commit_snapshots.append((str(row[0]), str(row[1])))
        super().commit()


def memory_db(
    factory: type[sqlite3.Connection] = sqlite3.Connection,
) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:", check_same_thread=False, factory=factory)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    if isinstance(conn, CommitTrackingConnection):
        conn.commit_snapshots = []
    return conn


def add_media(conn: sqlite3.Connection, path: Path) -> int:
    media_id = upsert_media(
        conn,
        {
            "path": str(path),
            "title": "Remote Worker Test",
            "sort_title": "remote worker test",
            "kind": "movie",
            "library": "Movies",
            "container": "mkv",
            "mime_type": "video/x-matroska",
            "size_bytes": path.stat().st_size,
            "hls_status": "pending",
            "source": "scan",
        },
    )
    conn.commit()
    return media_id


def test_worker_does_not_claim_hidden_duplicate(tmp_path: Path) -> None:
    conn = memory_db()
    visible_path = tmp_path / "visible.mkv"
    hidden_path = tmp_path / "hidden.mkv"
    visible_path.write_bytes(b"visible")
    hidden_path.write_bytes(b"hidden")
    visible_id = add_media(conn, visible_path)
    hidden_id = add_media(conn, hidden_path)
    conn.execute("UPDATE media SET duplicate_of_id = ? WHERE id = ?", (visible_id, hidden_id))
    queue_job(conn, hidden_id, priority=20, source="scan")

    assert claim_next_job(conn, worker_kind="remote", worker_id="mac", lease_seconds=120) is None
    assert get_job(conn, hidden_id)["status"] == "queued"


def write_minimal_package(root: Path, version: str) -> None:
    root.mkdir(parents=True)
    (root / "master.m3u8").write_text(
        "#EXTM3U\n#EXT-X-VERSION:7\n#EXT-X-STREAM-INF:BANDWIDTH=128000\nvariant.m3u8\n",
        encoding="utf-8",
    )
    (root / "variant.m3u8").write_text(
        """#EXTM3U
#EXT-X-VERSION:7
#EXT-X-PLAYLIST-TYPE:VOD
#EXT-X-TARGETDURATION:4
#EXT-X-MAP:URI="init.mp4"
#EXTINF:4.0,
segment.m4s
#EXT-X-ENDLIST
""",
        encoding="utf-8",
    )
    (root / "init.mp4").write_bytes(b"init")
    (root / "segment.m4s").write_bytes(b"segment")
    (root / "package.json").write_text(
        f'{{"version":"{version}","package_format_version":{HLS_PACKAGE_FORMAT_VERSION}}}\n',
        encoding="utf-8",
    )


def test_conversion_jobs_are_exclusive_and_expired_leases_requeue(tmp_path: Path) -> None:
    conn = memory_db()
    source = tmp_path / "source.mkv"
    source.write_bytes(b"media")
    media_id = add_media(conn, source)
    assert queue_job(conn, media_id, priority=5, source="manual") is True
    conn.commit()

    claimed = claim_next_job(
        conn,
        worker_kind="remote",
        worker_id="mac-a",
        lease_seconds=120,
    )
    assert claimed and claimed["media_id"] == media_id
    assert claim_next_job(conn, worker_kind="local", worker_id="server", lease_seconds=120) is None
    assert heartbeat_job(
        conn,
        media_id,
        worker_id="wrong-worker",
        lease_token=claimed["lease_token"],
        lease_seconds=120,
    ) is None

    conn.execute(
        "UPDATE playback_conversion_jobs SET lease_expires_at = '2000-01-01T00:00:00+00:00' WHERE media_id = ?",
        (media_id,),
    )
    expired = requeue_expired_jobs(conn)
    conn.commit()
    assert [job["media_id"] for job in expired] == [media_id]
    assert get_job(conn, media_id)["status"] == "queued"
    conn.close()


def test_expired_lease_requeue_does_not_overwrite_concurrent_completion_or_renewal(
    tmp_path: Path,
) -> None:
    for race in ("complete", "renew"):
        conn = memory_db(RaceConnection)
        source = tmp_path / f"{race}.mkv"
        source.write_bytes(b"media")
        media_id = add_media(conn, source)
        queue_job(conn, media_id, priority=5, source="manual")
        conn.commit()
        claimed = claim_next_job(conn, worker_kind="remote", worker_id="mac", lease_seconds=120)
        assert claimed
        conn.execute(
            "UPDATE playback_conversion_jobs SET lease_expires_at = '2000-01-01T00:00:00+00:00'"
        )
        conn.commit()

        conn.requeue_race = race
        assert requeue_expired_jobs(conn, now="2020-01-01T00:00:00+00:00") == []
        conn.commit()
        job = get_job(conn, media_id)
        assert job
        if race == "complete":
            assert job["status"] == "ready"
        else:
            assert job["status"] == "running"
            assert job["lease_expires_at"] == "2100-01-01T00:00:00+00:00"
        conn.close()


def test_worker_refuses_to_claim_when_media_tools_are_missing(monkeypatch, capsys) -> None:
    monkeypatch.setattr("hometv.worker.shutil.which", lambda _tool: None)

    assert worker_main(["--token", "worker-token", "--once"]) == 2
    assert "ffmpeg, ffprobe" in capsys.readouterr().err


def test_drain_signal_finishes_active_job_without_claiming_another(monkeypatch) -> None:
    worker = object.__new__(RemoteConversionWorker)
    worker.stop = threading.Event()
    handler = DrainSignalHandler(worker.stop)
    jobs = [{"media_id": 1}, {"media_id": 2}]
    claimed: list[int] = []
    processed: list[int] = []

    def claim():
        job = jobs.pop(0)
        claimed.append(int(job["media_id"]))
        return job

    def process(job) -> None:
        processed.append(int(job["media_id"]))
        handler(signal.SIGTERM, None)

    monkeypatch.setattr(worker, "claim", claim)
    monkeypatch.setattr(worker, "process", process)

    assert worker.run_slot(once=False, poll_seconds=0.01) == 1
    assert claimed == [1]
    assert processed == [1]
    assert jobs == [{"media_id": 2}]
    assert handler.received_signal == signal.SIGTERM


def test_worker_main_drains_all_slots_after_synthetic_signal(monkeypatch) -> None:
    class FakeWorker:
        def __init__(self) -> None:
            self.stop = threading.Event()
            self.lock = threading.Lock()
            self.all_started = threading.Event()
            self.started = 0
            self.finished = 0
            self.closed = False

        def run_slot(self, *, once: bool, poll_seconds: float) -> int:
            assert once is False
            assert poll_seconds == 1.0
            with self.lock:
                self.started += 1
                if self.started == 3:
                    self.all_started.set()
            assert self.all_started.wait(2)
            assert self.stop.wait(2)
            with self.lock:
                self.finished += 1
            return 1

        def close(self) -> None:
            self.closed = True

    worker = FakeWorker()
    monkeypatch.setattr("hometv.worker.RemoteConversionWorker", lambda **_kwargs: worker)
    monkeypatch.setattr("hometv.worker.shutil.which", lambda tool: f"/usr/bin/{tool}")
    installed: dict[signal.Signals, object] = {}
    trigger_threads: list[threading.Thread] = []

    def fake_signal(signum, handler):
        previous = installed.get(signum, signal.SIG_DFL)
        installed[signum] = handler
        if signum == signal.SIGTERM and isinstance(handler, DrainSignalHandler):
            trigger = threading.Thread(
                target=lambda: (worker.all_started.wait(2) and handler(signal.SIGTERM, None)),
                daemon=True,
            )
            trigger.start()
            trigger_threads.append(trigger)
        return previous

    monkeypatch.setattr("hometv.worker.signal.signal", fake_signal)

    assert worker_main(
        ["--token", "worker-token", "--concurrency", "3", "--poll-seconds", "1"]
    ) == 128 + signal.SIGTERM
    for trigger in trigger_threads:
        trigger.join(timeout=2)
    assert worker.started == 3
    assert worker.finished == 3
    assert worker.closed is True


def test_worker_main_once_still_runs_one_slot_and_returns_empty_code(monkeypatch) -> None:
    class FakeWorker:
        def __init__(self) -> None:
            self.stop = threading.Event()
            self.calls: list[tuple[bool, float]] = []
            self.closed = False

        def run_slot(self, *, once: bool, poll_seconds: float) -> int:
            self.calls.append((once, poll_seconds))
            return 0

        def close(self) -> None:
            self.closed = True

    worker = FakeWorker()
    monkeypatch.setattr("hometv.worker.RemoteConversionWorker", lambda **_kwargs: worker)
    monkeypatch.setattr("hometv.worker.shutil.which", lambda tool: f"/usr/bin/{tool}")
    monkeypatch.setattr("hometv.worker.signal.signal", lambda _signum, _handler: signal.SIG_DFL)

    assert worker_main(["--token", "worker-token", "--once", "--concurrency", "8"]) == 3
    assert worker.calls == [(True, 5.0)]
    assert worker.closed is True


def test_worker_main_removes_token_from_child_environment(monkeypatch) -> None:
    class FakeWorker:
        def __init__(self, token: str) -> None:
            self.stop = threading.Event()
            self.token = token

        def run_slot(self, *, once: bool, poll_seconds: float) -> int:
            assert once is True
            assert "HOME_TV_WORKER_TOKEN" not in os.environ
            return 0

        def close(self) -> None:
            pass

    created: list[FakeWorker] = []

    def make_worker(**kwargs):
        worker = FakeWorker(str(kwargs["token"]))
        created.append(worker)
        return worker

    monkeypatch.setenv("HOME_TV_WORKER_TOKEN", "secret-worker-token")
    monkeypatch.setattr("hometv.worker.RemoteConversionWorker", make_worker)
    monkeypatch.setattr("hometv.worker.shutil.which", lambda tool: f"/usr/bin/{tool}")
    monkeypatch.setattr("hometv.worker.signal.signal", lambda _signum, _handler: signal.SIG_DFL)

    assert worker_main(["--once"]) == 3
    assert [worker.token for worker in created] == ["secret-worker-token"]


def test_worker_upload_preserves_bytes_and_modes_without_file_mtimes(tmp_path: Path) -> None:
    worker = object.__new__(RemoteConversionWorker)
    worker.publish_root = tmp_path / "published"
    package = tmp_path / "package"
    nested = package / "video" / "source"
    nested.mkdir(parents=True)
    playlist = package / "master.m3u8"
    segment = nested / "segment_00000.m4s"
    playlist.write_bytes(b"#EXTM3U\n")
    segment.write_bytes(b"segment-bytes")
    playlist.chmod(0o640)
    segment.chmod(0o640)
    old_timestamp = 946684800
    os.utime(playlist, (old_timestamp, old_timestamp))
    os.utime(segment, (old_timestamp, old_timestamp))

    destination = worker._upload(package, "a" * 40)

    assert destination == worker.publish_root / ".remote-processing" / ("a" * 40)
    assert (destination / "master.m3u8").read_bytes() == b"#EXTM3U\n"
    assert (destination / "video/source/segment_00000.m4s").read_bytes() == b"segment-bytes"
    assert (destination / "master.m3u8").stat().st_mode & 0o777 == 0o640
    assert (destination / "video/source/segment_00000.m4s").stat().st_mode & 0o777 == 0o640
    assert int((destination / "master.m3u8").stat().st_mtime) != old_timestamp
    assert not list(destination.parent.glob(".copying-*"))


def test_worker_upload_rejects_invalid_staging_ids_and_symlinks(tmp_path: Path) -> None:
    worker = object.__new__(RemoteConversionWorker)
    worker.publish_root = tmp_path / "published"
    package = tmp_path / "package"
    package.mkdir()
    (package / "master.m3u8").write_text("#EXTM3U\n", encoding="utf-8")

    with pytest.raises(ValueError, match="staging identifier"):
        worker._upload(package, "../outside")
    assert not worker.publish_root.exists()

    package_link = tmp_path / "package-link"
    package_link.symlink_to(package, target_is_directory=True)
    with pytest.raises(ValueError, match="root must be a real directory"):
        worker._upload(package_link, "b" * 40)
    assert not worker.publish_root.exists()

    target = tmp_path / "outside-segment.m4s"
    target.write_bytes(b"outside")
    (package / "segment.m4s").symlink_to(target)
    with pytest.raises(OSError):
        worker._upload(package, "c" * 40)
    remote_root = worker.publish_root / ".remote-processing"
    assert not (remote_root / ("c" * 40)).exists()
    assert not list(remote_root.glob(".copying-*"))


def test_worker_upload_removes_partial_copy_after_failure(tmp_path: Path, monkeypatch) -> None:
    worker = object.__new__(RemoteConversionWorker)
    worker.publish_root = tmp_path / "published"
    package = tmp_path / "package"
    package.mkdir()
    (package / "master.m3u8").write_bytes(b"#EXTM3U\n")
    (package / "segment.m4s").write_bytes(b"segment")
    original_copy = worker_module._copy_open_package_file
    copied = 0

    def fail_second_copy(source_fd, destination, mode):
        nonlocal copied
        copied += 1
        if copied == 2:
            raise OSError("synthetic SMB interruption")
        return original_copy(source_fd, destination, mode)

    monkeypatch.setattr(worker_module, "_copy_open_package_file", fail_second_copy)

    with pytest.raises(OSError, match="synthetic SMB interruption"):
        worker._upload(package, "d" * 40)
    remote_root = worker.publish_root / ".remote-processing"
    assert not (remote_root / ("d" * 40)).exists()
    assert not list(remote_root.glob(".copying-*"))


def test_worker_upload_refuses_file_swapped_to_symlink_during_copy(
    tmp_path: Path, monkeypatch
) -> None:
    worker = object.__new__(RemoteConversionWorker)
    worker.publish_root = tmp_path / "published"
    package = tmp_path / "package"
    package.mkdir()
    segment = package / "segment.m4s"
    segment.write_bytes(b"inside")
    outside = tmp_path / "outside.m4s"
    outside.write_bytes(b"outside")
    original_open = worker_module.os.open
    swapped = False

    def swap_before_open(path, flags, *args, **kwargs):
        nonlocal swapped
        if path == "segment.m4s" and kwargs.get("dir_fd") is not None and not swapped:
            swapped = True
            segment.unlink()
            segment.symlink_to(outside)
        return original_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(worker_module.os, "open", swap_before_open)

    with pytest.raises(OSError):
        worker._upload(package, "e" * 40)
    remote_root = worker.publish_root / ".remote-processing"
    assert not (remote_root / ("e" * 40)).exists()
    assert not list(remote_root.glob(".copying-*"))


def test_worker_upload_refuses_directory_swapped_to_symlink_during_copy(
    tmp_path: Path, monkeypatch
) -> None:
    worker = object.__new__(RemoteConversionWorker)
    worker.publish_root = tmp_path / "published"
    package = tmp_path / "package"
    inside = package / "inside"
    inside.mkdir(parents=True)
    (inside / "segment.m4s").write_bytes(b"inside")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "escaped.m4s").write_bytes(b"outside")
    original_open = worker_module.os.open
    swapped = False

    def swap_before_open(path, flags, *args, **kwargs):
        nonlocal swapped
        if path == "inside" and kwargs.get("dir_fd") is not None and not swapped:
            swapped = True
            shutil.rmtree(inside)
            inside.symlink_to(outside, target_is_directory=True)
        return original_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(worker_module.os, "open", swap_before_open)

    with pytest.raises(OSError):
        worker._upload(package, "f" * 40)
    remote_root = worker.publish_root / ".remote-processing"
    assert not (remote_root / ("f" * 40)).exists()
    assert not list(remote_root.glob(".copying-*"))


def test_retryable_failure_stops_after_the_attempt_limit(tmp_path: Path) -> None:
    conn = memory_db()
    source = tmp_path / "source.mkv"
    source.write_bytes(b"media")
    media_id = add_media(conn, source)
    queue_job(conn, media_id, priority=20, source="scan")
    conn.commit()
    first = claim_next_job(conn, worker_kind="remote", worker_id="mac", lease_seconds=120)
    assert first
    assert fail_job(
        conn,
        media_id,
        worker_id="mac",
        lease_token=first["lease_token"],
        error="temporary",
        retryable=True,
        max_attempts=2,
    ) == "queued"
    second = claim_next_job(conn, worker_kind="remote", worker_id="mac", lease_seconds=120)
    assert second
    assert fail_job(
        conn,
        media_id,
        worker_id="mac",
        lease_token=second["lease_token"],
        error="still broken",
        retryable=True,
        max_attempts=2,
    ) == "error"
    conn.close()


def test_capability_filtered_claim_and_graceful_release_do_not_consume_attempt(tmp_path: Path) -> None:
    conn = memory_db()
    first_root = tmp_path / "movies"
    second_root = tmp_path / "downloads"
    first_root.mkdir()
    second_root.mkdir()
    first_path = first_root / "first.mkv"
    second_path = second_root / "second.mkv"
    first_path.write_bytes(b"media")
    second_path.write_bytes(b"media")
    first_id = add_media(conn, first_path)
    second_id = add_media(conn, second_path)
    queue_job(conn, first_id, priority=5, source="manual")
    queue_job(conn, second_id, priority=5, source="manual")
    conn.commit()

    claimed = claim_next_job(
        conn,
        worker_kind="remote",
        worker_id="download-worker",
        lease_seconds=120,
        eligible_path_prefixes=[str(second_root)],
    )

    assert claimed and claimed["media_id"] == second_id
    assert release_job(
        conn,
        second_id,
        worker_id="download-worker",
        lease_token=claimed["lease_token"],
        reason="draining",
    )
    released = get_job(conn, second_id)
    assert released["status"] == "queued"
    assert released["attempts"] == 0
    conn.close()


def test_finalization_extends_lease_and_protects_job_from_reaper(tmp_path: Path) -> None:
    conn = memory_db()
    source = tmp_path / "movie.mkv"
    source.write_bytes(b"media")
    media_id = add_media(conn, source)
    queue_job(conn, media_id, priority=5, source="manual")
    conn.commit()
    claimed = claim_next_job(conn, worker_kind="remote", worker_id="mac", lease_seconds=30)
    assert claimed
    original_expiry = datetime.fromisoformat(str(claimed["lease_expires_at"]))

    finalizing = begin_finalization_job(
        conn,
        media_id,
        worker_id="mac",
        lease_token=claimed["lease_token"],
        finalization_seconds=900,
    )

    assert finalizing and finalizing["finalizing_at"]
    assert finalizing["finalize_expires_at"] == finalizing["lease_expires_at"]
    assert datetime.fromisoformat(str(finalizing["lease_expires_at"])) > original_expiry
    heartbeat = heartbeat_job(
        conn, media_id, worker_id="mac", lease_token=claimed["lease_token"],
        lease_seconds=120, progress={"stage": "uploading", "percent": 98},
    )
    assert heartbeat and heartbeat["progress"] == {"stage": "validating", "percent": 99.0}
    assert requeue_expired_jobs(
        conn,
        now=(original_expiry + timedelta(seconds=1)).isoformat(),
    ) == []
    conn.close()


def test_publication_volume_identity_and_worker_identity_are_stable(tmp_path: Path) -> None:
    publish_root = tmp_path / "transcodes"
    volume_id = ensure_volume_identity(publish_root)
    assert ensure_volume_identity(publish_root) == volume_id

    worker = object.__new__(RemoteConversionWorker)
    worker.publish_root = publish_root
    worker.expected_volume_id = volume_id
    worker._validate_publication_volume()
    worker.expected_volume_id = "different-volume"
    with pytest.raises(RuntimeError, match="identity does not match"):
        worker._validate_publication_volume()

    identity_file = tmp_path / "config" / "worker-id"
    worker_id = load_worker_id(None, identity_file)
    assert load_worker_id(None, identity_file) == worker_id
    assert identity_file.stat().st_mode & 0o777 == 0o600


def test_server_can_queue_for_remote_workers_without_starting_local_threads(
    tmp_path: Path, monkeypatch
) -> None:
    conn = memory_db()
    source = tmp_path / "remote-only.mkv"
    source.write_bytes(b"media")
    media_id = add_media(conn, source)
    remote_only = Settings(data_dir=tmp_path / "data", playback_conversion_workers=0)
    monkeypatch.setattr(app_module, "settings", remote_only)
    app_module.PLAYBACK_CONVERSION_WORKERS.clear()
    app_module.PLAYBACK_CONVERSION_JOBS.clear()
    app_module.PLAYBACK_CONVERSION_QUEUE_TOKENS.clear()
    app_module.PLAYBACK_CONVERSION_QUEUE_PRIORITIES.clear()
    row = conn.execute("SELECT * FROM media WHERE id = ?", (media_id,)).fetchone()

    assert app_module.queue_playback_conversion_rows([row], source="manual", conn=conn) == 1
    assert get_job(conn, media_id)["status"] == "queued"
    assert app_module.PLAYBACK_CONVERSION_WORKERS == []
    assert app_module.PLAYBACK_CONVERSION_QUEUE.empty()
    conn.close()


def test_worker_path_mapping_and_canonical_plan_are_mount_independent(tmp_path: Path) -> None:
    mapping = parse_path_mapping(f"/downloads={tmp_path}")
    local_source = map_server_path("/downloads/show/episode.mkv", [mapping])
    assert local_source == tmp_path / "show" / "episode.mkv"

    local_subtitle = tmp_path / "show" / "episode.en.srt"
    local_plan = {
        "source": {"path": str(local_source)},
        "hls": {"subtitles": [{"sidecar": True, "path": str(local_subtitle)}]},
    }
    canonical = canonicalize_plan(
        local_plan,
        server_source="/downloads/show/episode.mkv",
        sidecar_paths={str(local_subtitle.resolve()): "/downloads/show/episode.en.srt"},
    )
    assert canonical["source"]["path"] == "/downloads/show/episode.mkv"
    assert canonical["hls"]["subtitles"][0]["path"] == "/downloads/show/episode.en.srt"


def test_default_worker_mappings_use_the_media_share_roots() -> None:
    mappings = dict(default_path_mappings())

    assert mappings["/data"] == Path("/Volumes/fast/home-tv")
    assert mappings["/data/movies"] == Path("/Volumes/fast/Movies")
    assert mappings["/data/tv"] == Path("/Volumes/fast/TV")
    assert mappings["/data/music"] == Path("/Volumes/fast/Music")
    assert mappings["/downloads"] == Path("/Volumes/bulk1/downloads")
    assert mappings["/subtitles"] == Path("/Volumes/fast/home-tv/subtitles")


def test_default_worker_publication_uses_the_bulk_share(monkeypatch) -> None:
    monkeypatch.delenv("HOME_TV_WORKER_PUBLISH_ROOT", raising=False)

    args = build_parser().parse_args([])

    assert args.publish_root == Path("/Volumes/bulk1/home-tv/transcodes")


def test_worker_resolves_unique_smb_alias_by_server_identity(tmp_path: Path) -> None:
    album = tmp_path / "album"
    album.mkdir()
    alias = album / "1O7YW9~B"
    alias.write_bytes(b"unique flac payload")
    stat = alias.stat()

    resolved = resolve_mapped_file(
        "/downloads/album/an overlong canonical track name.flac",
        [("/downloads", tmp_path)],
        {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns + 99},
    )

    assert resolved == alias


def test_worker_does_not_treat_ordinary_identity_matching_sibling_as_smb_alias(tmp_path: Path) -> None:
    album = tmp_path / "album"
    album.mkdir()
    sibling = album / "another-track.flac"
    sibling.write_bytes(b"same size")
    stat = sibling.stat()

    with pytest.raises(FileNotFoundError, match="no identity-matching SMB alias"):
        resolve_mapped_file(
            "/downloads/album/missing-track.flac",
            [("/downloads", tmp_path)],
            {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns},
        )


def test_worker_rejects_ambiguous_identity_matching_smb_aliases(tmp_path: Path) -> None:
    album = tmp_path / "album"
    album.mkdir()
    first = album / "ABCDEF~1"
    second = album / "ABCDEF~2"
    first.write_bytes(b"duplicate identity")
    second.write_bytes(b"duplicate identity")
    timestamp = first.stat().st_mtime_ns
    os.utime(first, ns=(timestamp, timestamp))
    os.utime(second, ns=(timestamp, timestamp))

    with pytest.raises(RuntimeError, match="ambiguous SMB aliases") as raised:
        resolve_mapped_file(
            "/downloads/album/missing-track.flac",
            [("/downloads", tmp_path)],
            {"size": first.stat().st_size, "mtime_ns": timestamp},
        )
    assert "ABCDEF~1" in str(raised.value)
    assert "ABCDEF~2" in str(raised.value)


def test_worker_does_not_resolve_smb_alias_without_complete_identity(tmp_path: Path) -> None:
    album = tmp_path / "album"
    album.mkdir()
    (album / "ABCDEF~1").write_bytes(b"payload")

    with pytest.raises(FileNotFoundError, match="Mapped media source does not exist"):
        resolve_mapped_file(
            "/downloads/album/missing-track.flac",
            [("/downloads", tmp_path)],
            {"size": 7, "mtime_ns": None},
        )


def test_worker_rejects_exact_path_with_different_server_identity(tmp_path: Path) -> None:
    source = tmp_path / "movie.flac"
    source.write_bytes(b"local payload")
    stat = source.stat()

    with pytest.raises(RuntimeError, match="identity differs"):
        resolve_mapped_file(
            "/downloads/movie.flac",
            [("/downloads", tmp_path)],
            {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns + 10_000},
        )


def test_worker_alias_resolved_sidecar_keeps_canonical_path_and_format(tmp_path: Path) -> None:
    media = tmp_path / "movie.mkv"
    media.write_bytes(b"media")
    alias = tmp_path / "ABCDEF~1"
    alias.write_text("1\n00:00:00,000 --> 00:00:01,000\nHello\n", encoding="utf-8")
    stat = alias.stat()
    server_sidecar = "/downloads/an overlong English subtitle filename.srt"
    local_sidecar = resolve_mapped_file(
        server_sidecar,
        [("/downloads", tmp_path)],
        {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns},
    )
    manager = HlsManager(Settings(data_dir=tmp_path / "data"))
    plan = manager.build_plan(
        media,
        {
            "format": {"duration": "1.0"},
            "streams": [
                {
                    "index": 0,
                    "codec_type": "audio",
                    "codec_name": "aac",
                    "sample_rate": "48000",
                    "channels": 2,
                }
            ],
        },
        subtitle_sources=[
            {
                "path": str(local_sidecar),
                "format": Path(server_sidecar).suffix.lstrip("."),
                "language": "eng",
                "label": "English",
            }
        ],
    )

    assert plan["hls"]["subtitles"][0]["codec"] == "srt"
    canonical = canonicalize_plan(
        plan,
        server_source="/downloads/movie.mkv",
        sidecar_paths={str(local_sidecar.resolve()): server_sidecar},
    )
    assert canonical["hls"]["subtitles"][0]["path"] == server_sidecar


def test_version_context_produces_the_same_version_across_mount_paths(tmp_path: Path) -> None:
    manager = HlsManager(Settings(data_dir=tmp_path / "data"))
    first = tmp_path / "mount-a" / "movie.mkv"
    second = tmp_path / "mount-b" / "movie.mkv"
    first.parent.mkdir()
    second.parent.mkdir()
    first.write_bytes(b"same media")
    second.write_bytes(b"same media")
    plan = {"source": {"path": "/downloads/movie.mkv"}, "hls": {"subtitles": []}}
    context = {
        "source_path": "/downloads/movie.mkv",
        "source_identity": {"size": 10, "mtime_ns": 123},
        "sidecar_identity": [],
        "plan": plan,
    }
    assert manager.package_version(first, plan, version_context=context) == manager.package_version(
        second, plan, version_context=context
    )


def test_worker_token_is_scoped_and_completed_package_is_published(
    tmp_path: Path,
    monkeypatch,
) -> None:
    conn = memory_db(CommitTrackingConnection)
    source = tmp_path / "movie.mkv"
    source.write_bytes(b"remote media")
    media_id = add_media(conn, source)
    conn.execute(
        "UPDATE media SET hls_status = 'failed', hls_error = 'old worker failure' WHERE id = ?",
        (media_id,),
    )
    queue_job(conn, media_id, priority=5, source="manual")
    conn.commit()
    test_settings = Settings(data_dir=tmp_path / "data", admin_users="owner")
    test_hls = HlsManager(test_settings)
    monkeypatch.setattr(app_module, "settings", test_settings)
    monkeypatch.setattr(app_module, "hls", test_hls)

    def override_db():
        yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        browser = TestClient(app_module.app)
        assert browser.post(
            "/api/auth/register",
            json={"username": "owner", "password": "correct horse battery staple"},
        ).status_code == 200
        created = browser.post("/api/tokens", json={"name": "Mac worker", "scope": "worker"})
        assert created.status_code == 200
        token = created.json()["token"]
        assert token.startswith("htw_")
        worker = TestClient(app_module.app)
        headers = {"Authorization": f"Bearer {token}"}
        assert worker.get("/api/me", headers=headers).status_code == 403

        incompatible = worker.post(
            "/api/workers/conversions/claim",
            headers=headers,
            json={
                "worker_id": "old-mac",
                "protocol_version": "unsupported",
                "app_version": "old",
                "path_prefixes": ["/"],
                "concurrency": 1,
                "ffmpeg_threads": 1,
            },
        )
        assert incompatible.status_code == 409

        claim = worker.post(
            "/api/workers/conversions/claim",
            headers=headers,
            json={
                "worker_id": "test-mac",
                "protocol_version": WORKER_PROTOCOL_VERSION,
                "app_version": "test",
                "path_prefixes": ["/"],
                "concurrency": 1,
                "ffmpeg_threads": 1,
            },
        )
        assert claim.status_code == 200
        job = claim.json()["job"]
        assert job["media_id"] == media_id
        registry = browser.get("/api/admin/conversion-workers")
        assert registry.status_code == 200
        registered = registry.json()["items"]
        assert len(registered) == 1
        assert registered[0]["worker_id"] == "test-mac"
        assert registered[0]["protocol_version"] == WORKER_PROTOCOL_VERSION
        assert registered[0]["online"] is True
        claimed_media = conn.execute(
            "SELECT hls_status, hls_error FROM media WHERE id = ?", (media_id,)
        ).fetchone()
        assert tuple(claimed_media) == ("processing", None)
        plan = {
            "schema_version": 1,
            "source": {"path": str(source), "duration_seconds": 4.0},
            "hls": {"video": {}, "audio": [], "subtitles": []},
            "warnings": [],
        }
        context = app_module._worker_version_context(source, [], plan)
        version = test_hls.package_version(source, plan, version_context=context)
        write_minimal_package(test_settings.remote_processing_dir / job["staging_id"], version)
        assert isinstance(conn, CommitTrackingConnection)
        conn.tracked_media_id = media_id
        conn.commit_snapshots.clear()
        completed = worker.post(
            f"/api/workers/conversions/{media_id}/complete",
            headers=headers,
            json={
                "worker_id": "test-mac",
                "lease_token": job["lease_token"],
                "staging_id": job["staging_id"],
                "version": version,
                "probe": {},
                "plan": plan,
            },
        )
        assert completed.status_code == 200, completed.text
        assert test_hls.current_version(media_id) == version
        row = conn.execute("SELECT hls_status, hls_version FROM media WHERE id = ?", (media_id,)).fetchone()
        assert tuple(row) == ("ready", version)
        assert get_job(conn, media_id)["status"] == "ready"
        assert ("ready", "running") not in conn.commit_snapshots
        assert conn.commit_snapshots[-1] == ("ready", "ready")
    finally:
        app_module.app.dependency_overrides.clear()
        conn.close()


def test_remote_worker_packages_multilingual_media_end_to_end(
    tmp_path: Path,
    monkeypatch,
) -> None:
    source = make_problem_video(tmp_path, duration=6, audio_languages=("eng", "pol"))
    conn = memory_db()
    media_id = add_media(conn, source)
    queue_job(conn, media_id, priority=5, source="manual")
    conn.commit()
    test_settings = Settings(
        data_dir=tmp_path / "server-data",
        admin_users="owner",
        playback_ffmpeg_threads=2,
        hls_x264_preset="ultrafast",
    )
    test_hls = HlsManager(test_settings)
    monkeypatch.setattr(app_module, "settings", test_settings)
    monkeypatch.setattr(app_module, "hls", test_hls)

    def override_db():
        yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    browser = TestClient(app_module.app)
    remote = None
    try:
        assert browser.post(
            "/api/auth/register",
            json={"username": "owner", "password": "correct horse battery staple"},
        ).status_code == 200
        token = browser.post(
            "/api/tokens",
            json={"name": "FFmpeg worker", "scope": "worker"},
        ).json()["token"]
        from hometv.worker import RemoteConversionWorker

        remote = RemoteConversionWorker(
            server_url="https://testserver",
            token=token,
            worker_id="ffmpeg-mac",
            mappings=[("/", Path("/"))],
            publish_root=test_settings.transcode_dir,
            scratch_root=tmp_path / "scratch",
        )
        remote.client.close()
        remote.client = TestClient(app_module.app, headers={"Authorization": f"Bearer {token}"})
        job = remote.claim()
        assert job and job["media_id"] == media_id
        remote.process(job)

        version = test_hls.current_version(media_id)
        assert version
        assert test_hls.package_ready(media_id, version)
        thumbnail = test_hls.thumbnail_path(media_id)
        assert thumbnail and thumbnail.read_bytes().startswith(b"\xff\xd8")

        def unexpected_subprocess(*args, **kwargs):
            raise AssertionError("Artwork requests must not launch a process")

        with monkeypatch.context() as artwork_patch:
            artwork_patch.setattr("subprocess.run", unexpected_subprocess)
            artwork_patch.setattr("subprocess.Popen", unexpected_subprocess)
            art_response = browser.get(f"/api/media/{media_id}/art")
        assert art_response.status_code == 200
        assert art_response.content == thumbnail.read_bytes()
        master = test_hls.version_dir(media_id, version) / "master.m3u8"
        master_text = master.read_text(encoding="utf-8")
        assert 'LANGUAGE="eng"' in master_text
        assert 'LANGUAGE="pol"' in master_text
        row = conn.execute("SELECT hls_status, hls_version FROM media WHERE id = ?", (media_id,)).fetchone()
        assert tuple(row) == ("ready", version)
    finally:
        if remote is not None:
            remote.close()
        app_module.app.dependency_overrides.clear()
        conn.close()
