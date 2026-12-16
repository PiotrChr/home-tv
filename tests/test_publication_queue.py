from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from hometv import publication_queue as q
from hometv.conversion_jobs import claim_next_job, complete_job, get_job, heartbeat_job, queue_job, requeue_expired_jobs
from hometv.publisher import publish_one
from hometv.worker import RemoteConversionWorker
from hometv.worker_protocol import ensure_volume_identity
from tests.test_remote_worker import add_media, memory_db, write_minimal_package


def setup_queue(tmp_path):
    conn = memory_db()
    source = tmp_path / "movie.mkv"
    source.write_bytes(b"movie")
    media_id = add_media(conn, source)
    queue_job(conn, media_id, priority=20, source="test")
    conn.commit()
    job = claim_next_job(conn, worker_kind="remote", worker_id="encoder", lease_seconds=120)
    ssd = tmp_path / "ssd"
    ssd.mkdir()
    ensure_volume_identity(ssd)
    settings = SimpleNamespace(publication_staging_root=ssd, publication_reserve_gb=1,
        publication_max_gb=5, publication_min_free_gb=0)
    version = "v0123456789abcdef"
    payload = {"worker_id": "encoder", "lease_token": job["lease_token"], "staging_id": job["staging_id"],
               "version": version, "probe": {}, "plan": {}}
    write_minimal_package(ssd / ".remote-processing" / job["staging_id"], version)
    manager = SimpleNamespace(validate_package=lambda _: {})
    q.reserve(settings, conn, job)
    return conn, settings, job, payload, manager


def test_handoff_is_atomic_idempotent_and_frees_encoder(tmp_path):
    conn, settings, job, payload, manager = setup_queue(tmp_path)
    assert q.enqueue(settings, conn, job["media_id"], payload, manager)["status"] == "queued"
    after = get_job(conn, job["media_id"])
    assert after["status"] == "running"  # never marks playback ready at SSD handoff
    assert after["worker_id"] == q.PUBLISHER_ID
    assert not heartbeat_job(conn, job["media_id"], worker_id="encoder", lease_token=payload["lease_token"], lease_seconds=120)
    assert q.enqueue(settings, conn, job["media_id"], payload, manager)["status"] == "queued"
    assert conn.execute("SELECT COUNT(*) FROM publication_queue").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM publication_reservations").fetchone()[0] == 0
    with pytest.raises(ValueError):
        q.enqueue(settings, conn, job["media_id"], {**payload, "lease_token": "wrong"}, manager)


def test_draining_preferred_worker_does_not_reserve_other_workers_backlog(tmp_path):
    from hometv.conversion_jobs import utcnow
    conn=memory_db();source=tmp_path/'movie.mkv';source.write_bytes(b'movie')
    media_id=add_media(conn,source);queue_job(conn,media_id,priority=20,source='test')
    for worker in ['preferred','available']:
        conn.execute('''INSERT INTO conversion_workers
            (worker_id,display_name,protocol_version,app_version,path_prefixes,first_seen_at,last_seen_at)
            VALUES (?,?, '1','test','["/"]',?,?)''',(worker,worker,utcnow(),utcnow()))
    conn.execute("INSERT INTO conversion_worker_drains VALUES ('preferred','deployment')")
    conn.commit()
    assert claim_next_job(conn,worker_kind='remote',worker_id='preferred',lease_seconds=120) is None
    job=claim_next_job(conn,worker_kind='remote',worker_id='available',lease_seconds=120,
                       worker_priority_order='preferred,available',eligible_path_prefixes=['/'])
    assert job and job['media_id']==media_id


def test_expired_publisher_lease_does_not_reencode_and_restart_reclaims(tmp_path):
    conn, settings, job, payload, manager = setup_queue(tmp_path)
    q.enqueue(settings, conn, job["media_id"], payload, manager)
    first = q.next_publication(conn)
    conn.execute("UPDATE playback_conversion_jobs SET lease_expires_at='2000-01-01'")
    conn.commit()
    assert not requeue_expired_jobs(conn)
    second = q.next_publication(conn)
    assert first["payload"] == second["payload"]
    assert get_job(conn, job["media_id"])["attempts"] == 1


def test_failed_hdd_copy_retains_ssd_and_can_retry(tmp_path):
    conn, settings, job, payload, manager = setup_queue(tmp_path)
    q.enqueue(settings, conn, job["media_id"], payload, manager)
    queued = q.next_publication(conn)

    class Client:
        def _upload(self, *_):
            raise OSError("HDD unavailable")

    with pytest.raises(OSError):
        publish_one(Client(), queued, settings.publication_staging_root)
    q.retry(conn, job["media_id"], job["staging_id"], "HDD unavailable")
    assert (settings.publication_staging_root / ".remote-processing" / job["staging_id"]).exists()
    assert not q.next_publication(conn)  # backoff
    conn.execute("UPDATE publication_queue SET retry_at=0")
    conn.commit()
    assert q.next_publication(conn)


def test_ack_requires_hdd_ready_and_crash_after_complete_only_cleans_ssd(tmp_path):
    conn, settings, job, payload, manager = setup_queue(tmp_path)
    q.enqueue(settings, conn, job["media_id"], payload, manager)
    dispatched = q.next_publication(conn)
    with pytest.raises(ValueError):
        q.acknowledge(settings, conn, job["media_id"], job["staging_id"], 1, 2)
    with pytest.raises(ValueError):
        q.acknowledge(settings, conn, job["media_id"], job["staging_id"], 1, 2, cleanup_done=True)
    completion = dispatched["payload"]
    complete_job(conn, job["media_id"], worker_id=q.PUBLISHER_ID, lease_token=completion["lease_token"])
    assert q.next_publication(conn)["already_ready"]
    q.acknowledge(settings, conn, job["media_id"], job["staging_id"], 1, 2)
    assert not (settings.publication_staging_root / ".remote-processing" / job["staging_id"]).exists()
    receipt = q.queue_snapshot(conn)["items"][0]
    assert receipt["state"] == "ready" and receipt["copy_seconds"] == 1
    assert conn.execute("SELECT payload FROM publication_queue").fetchone()[0] == "{}"


def test_cancel_retains_package_without_publishing(tmp_path):
    conn, settings, job, payload, manager = setup_queue(tmp_path)
    q.enqueue(settings, conn, job["media_id"], payload, manager)
    conn.execute("UPDATE playback_conversion_jobs SET cancel_requested=1")
    conn.commit()
    assert not q.next_publication(conn)
    assert q.queue_snapshot(conn)["items"][0]["state"] == "cancelled"
    assert (settings.publication_staging_root / ".remote-processing" / job["staging_id"]).exists()


def test_backpressure_counts_inflight_reservations_and_missing_mount(tmp_path, monkeypatch):
    conn, settings, job, payload, manager = setup_queue(tmp_path)
    monkeypatch.setattr(q.shutil, "disk_usage", lambda _: SimpleNamespace(free=10*q.GIB))
    assert q.admission_available(settings, conn)
    settings.publication_max_gb = 1
    assert not q.admission_available(settings, conn)
    settings.publication_max_gb = 5
    monkeypatch.setattr(q.shutil, "disk_usage", lambda _: SimpleNamespace(free=q.GIB))
    assert not q.admission_available(settings, conn)
    settings.publication_staging_root = tmp_path / "missing"
    with pytest.raises(RuntimeError):
        q.admission_available(settings, conn)


def test_worker_rejects_swapped_ssd_mount_and_uses_ssd_only(tmp_path):
    conn, settings, job, payload, manager = setup_queue(tmp_path)
    ssd = settings.publication_staging_root
    source = ssd / ".remote-processing" / job["staging_id"]
    destination = tmp_path / "other-ssd"
    destination.mkdir()
    worker = RemoteConversionWorker.__new__(RemoteConversionWorker)
    worker.publish_root = tmp_path / "hdd"
    worker.expected_staging_volume_id = ensure_volume_identity(ssd)
    ensure_volume_identity(destination)
    with pytest.raises(RuntimeError, match="identity changed"):
        worker._upload(source, "a"*40, destination_root=destination)
    worker.expected_staging_volume_id = ensure_volume_identity(destination)
    result = worker._upload(source, "a"*40, destination_root=destination)
    assert (result / "master.m3u8").exists()
    assert not worker.publish_root.exists()


def test_real_conversion_handoff_and_publisher_end_to_end(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from hometv import app as app_module
    from hometv.config import Settings
    from hometv.transcode import HlsManager
    from tests.playback_harness import make_problem_video
    source = make_problem_video(tmp_path, duration=6, audio_languages=("eng", "pol"))
    conn = memory_db()
    media_id = add_media(conn, source)
    queue_job(conn, media_id, priority=5, source="manual")
    conn.commit()
    ssd = tmp_path / "ssd"
    ssd.mkdir()
    settings = Settings(data_dir=tmp_path / "server", publication_staging_root=ssd,
        publication_min_free_gb=0, publication_reserve_gb=0, admin_users="owner",
        playback_ffmpeg_threads=2, hls_x264_preset="ultrafast")
    manager = HlsManager(settings)
    monkeypatch.setattr(app_module, "settings", settings)
    monkeypatch.setattr(app_module, "hls", manager)
    app_module.app.dependency_overrides[app_module.db] = lambda: conn
    browser = TestClient(app_module.app)
    try:
        assert browser.post("/api/auth/register", json={"username": "owner", "password": "correct horse battery staple"}).status_code == 200
        token = browser.post("/api/tokens", json={"name": "queue test", "scope": "worker"}).json()["token"]
        headers = {"Authorization": f"Bearer {token}"}
        worker = RemoteConversionWorker(server_url="https://testserver", token=token, worker_id="encoder",
            mappings=[("/", Path("/"))], publish_root=settings.transcode_dir,
            scratch_root=tmp_path / "scratch", staging_root=ssd)
        worker.client.close()
        worker.client = TestClient(app_module.app, headers=headers)
        worker.expected_staging_volume_id = ensure_volume_identity(ssd)
        worker.expected_volume_id = ensure_volume_identity(settings.transcode_dir)
        # Old workers honour the server-side drain without a binary update.
        assert worker.request("POST", "/api/workers/drain", json={"worker_id": "encoder", "draining": True})["draining"]
        assert worker.claim() is None
        assert conn.execute("SELECT status FROM conversion_workers WHERE worker_id='encoder'").fetchone()[0] == "draining"
        worker.request("POST", "/api/workers/drain", json={"worker_id": "encoder", "draining": False})
        job = worker.claim()
        assert job["publication_mode"] == "ssd"
        worker.process(job)
        assert get_job(conn, media_id)["worker_id"] == q.PUBLISHER_ID
        assert get_job(conn, media_id)["status"] == "running"
        assert manager.current_version(media_id) is None
        dispatched = worker.request("POST", "/api/workers/publications/next")["job"]
        assert publish_one(worker, dispatched, ssd)["status"] == "ready"
        assert get_job(conn, media_id)["status"] == "ready"
        assert get_job(conn, media_id)["worker_id"] == "encoder"
        assert manager.package_ready(media_id)
        assert q.queue_snapshot(conn)["pending"] == 0
    finally:
        app_module.app.dependency_overrides.clear()
        conn.close()


def test_overlapping_publisher_process_cannot_start(tmp_path):
    import fcntl
    from hometv.publisher import main
    lock_path = tmp_path / "publisher.lock"
    with lock_path.open("a") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(BlockingIOError):
            main(["--lock-file", str(lock_path), "--once"])


def test_publisher_startup_reads_credential_and_checks_both_volumes(tmp_path, monkeypatch):
    from hometv import publisher
    ssd = tmp_path / "ssd"
    ssd.mkdir()
    identity = ensure_volume_identity(ssd)
    token = tmp_path / "token"
    token.write_text("htw_private_test_credential")
    monkeypatch.setenv("HOME_TV_WORKER_TOKEN_FILE", str(token))

    class Client:
        def __init__(self, **kwargs):
            assert kwargs["token"] == token.read_text()
        def request(self, method, route):
            return {"volume_id": "hdd", "publication_volume_id": identity} if route.endswith("info") else {"job": None}
        def _validate_publication_volume(self):
            assert self.expected_volume_id == "hdd"
        def close(self):
            pass

    monkeypatch.setattr(publisher, "RemoteConversionWorker", Client)
    assert publisher.main(["--lock-file", str(tmp_path / "lock"), "--ssd-root", str(ssd), "--once"]) == 0
