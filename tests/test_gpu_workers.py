from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from hometv import app as app_module
from hometv.config import Settings
from hometv.conversion_jobs import claim_media_job, claim_next_job, complete_job, get_job, queue_job
from hometv.database import ensure_conversion_worker_columns
from hometv.transcode import HlsManager
from hometv.worker import select_video_encoder
from hometv.worker_protocol import WORKER_PROTOCOL_VERSION
from tests.test_remote_worker import add_media, memory_db


def register(conn, name="pcnode2", prefixes=None, status="idle", concurrency=1):
    app_module.register_conversion_worker(
        conn,
        app_module.WorkerRegistrationRequest(
            worker_id=name, protocol_version=WORKER_PROTOCOL_VERSION,
            app_version="test", path_prefixes=prefixes or ["/"],
            concurrency=concurrency, video_encoder="h264_nvenc",
        ), status=status,
    )


def queued(conn, path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"test-media")
    media_id = add_media(conn, path)
    queue_job(conn, media_id, priority=5, source="manual")
    conn.commit()
    return media_id


def claim(conn, name="local", order="pcnode2,local", **kwargs):
    return claim_next_job(
        conn, worker_kind="local" if name == "local" else "remote",
        worker_id=name, lease_seconds=120, worker_priority_order=order,
        local_worker_capacity=1, **kwargs,
    )


def test_gpu_claims_first_and_cpu_takes_overflow(tmp_path):
    conn = memory_db()
    first = queued(conn, tmp_path / "first.mkv")
    second = queued(conn, tmp_path / "second.mkv")
    register(conn)
    assert claim(conn)["media_id"] == second  # Equal speeds split an idle two-job queue.
    assert get_job(conn, first)["attempts"] == 0
    assert claim(conn, "pcnode2")["media_id"] == first
    assert claim(conn, "pcnode2") is None  # Capacity enforced in the same transaction.


@pytest.mark.parametrize("state", ["offline", "draining", "error", "stale", "wrong-path", "absent"])
def test_cpu_fallback_for_unavailable_gpu(tmp_path, state):
    conn = memory_db()
    media_id = queued(conn, tmp_path / "movie.mkv")
    if state != "absent":
        register(conn, prefixes=["/unmounted"] if state == "wrong-path" else None,
                 status=state if state in {"offline", "draining", "error"} else "idle")
        if state == "stale":
            conn.execute("UPDATE conversion_workers SET last_seen_at = '2000-01-01T00:00:00+00:00'")
            conn.commit()
    assert claim(conn)["media_id"] == media_id


def test_preference_can_be_disabled_or_reversed(tmp_path):
    for order in ("", "local,pcnode2"):
        conn = memory_db()
        media_id = queued(conn, tmp_path / "movie.mkv")
        register(conn)
        if order:
            assert claim(conn, "pcnode2", order=order) is None
        assert claim(conn, order=order)["media_id"] == media_id


def test_specific_local_claim_obeys_priority_and_path_coverage(tmp_path):
    conn = memory_db()
    movie = queued(conn, tmp_path / "movies" / "movie.mkv")
    music = queued(conn, tmp_path / "music" / "song.flac")
    register(conn, prefixes=[str(tmp_path / "movies")])
    kwargs = dict(worker_kind="local", worker_id="pcnode1:thread", lease_seconds=120,
                  worker_priority_order="pcnode2,local")
    assert claim_media_job(conn, movie, **kwargs) is None
    assert claim_media_job(conn, music, **kwargs)["media_id"] == music


def test_higher_priority_remote_worker_precedes_other_remotes(tmp_path):
    conn = memory_db()
    media_id = queued(conn, tmp_path / "movie.mkv")
    register(conn)
    register(conn, name="other")
    assert claim(conn, "other") is None
    assert claim(conn, "pcnode2")["media_id"] == media_id


def test_existing_worker_registry_migrates_idempotently():
    conn = memory_db()
    conn.execute("ALTER TABLE conversion_workers DROP COLUMN video_encoder")
    ensure_conversion_worker_columns(conn)
    ensure_conversion_worker_columns(conn)
    register(conn)
    assert conn.execute("SELECT video_encoder FROM conversion_workers").fetchone()[0] == "h264_nvenc"


def test_nvenc_requires_real_encode_and_auto_falls_back(monkeypatch):
    calls = []
    def run(args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 1, "", "No capable devices found")
    monkeypatch.setattr("hometv.worker.subprocess.run", run)
    assert select_video_encoder("cpu") == "libx264"
    assert not calls
    with pytest.raises(RuntimeError, match="No capable devices"):
        select_video_encoder("nvenc", gpu=1)
    assert calls[0][calls[0].index("-gpu") + 1] == "1"
    assert select_video_encoder("auto") == "libx264"
    monkeypatch.setattr("hometv.worker.subprocess.run", lambda args, **kw: subprocess.CompletedProcess(args, 0, "", ""))
    assert select_video_encoder("auto") == "h264_nvenc"


@pytest.mark.parametrize("encoder", ["libx264", "h264_nvenc"])
@pytest.mark.parametrize("action", ["copy", "transcode"])
def test_gpu_and_cpu_keep_browser_safe_hls_contract(tmp_path, monkeypatch, encoder, action):
    manager = HlsManager(Settings(data_dir=tmp_path, hls_video_encoder=encoder,
                                  hls_nvenc_gpu=1, hls_nvenc_cq=23, hls_nvenc_preset="p5"))
    commands = []
    monkeypatch.setattr(manager, "_run_ffmpeg", lambda media_id, command, log: commands.append(command))
    manager._package_video(1, Path("movie.mkv"), tmp_path, {"source_index": 0, "action": action})
    command = commands[0]
    assert command[command.index("-c:v") + 1] == ("copy" if action == "copy" else encoder)
    if action == "transcode":
        assert command[command.index("-pix_fmt") + 1] == "yuv420p"
        assert "expr:gte(t,n_forced*4)" in command
        if encoder == "h264_nvenc":
            assert "-crf" not in command
            assert command[command.index("-forced-idr") + 1] == "1"
            assert command[command.index("-gpu") + 1] == "1"
            assert command[command.index("-cq") + 1] == "23"
    else:
        assert "-gpu" not in command


def test_twenty_times_faster_gpu_keeps_backlog_until_cpu_would_finish_earlier(tmp_path):
    conn = memory_db()
    ids = [queued(conn, tmp_path / f"movie-{i}.mkv") for i in range(21)]
    register(conn)
    weights = "pcnode2=20,local=1"
    assert claim(conn, "pcnode2", worker_speed_weights=weights)["media_id"] == ids[0]
    # GPU can finish the next 19 equal jobs before (or tied with) one CPU job.
    cpu = claim(conn, worker_speed_weights=weights)
    assert cpu["media_id"] == ids[20]
    assert all(get_job(conn, mid)["status"] == "queued" for mid in ids[1:20])


@pytest.mark.parametrize("concurrency", [1, 2, 4])
@pytest.mark.parametrize("cpu_claims_first", [False, True])
@pytest.mark.parametrize("duration", [300, 30.319])
def test_three_to_one_pool_pressure_splits_four_equal_jobs(tmp_path, concurrency, cpu_claims_first, duration):
    conn = memory_db()
    ids = [queued(conn, tmp_path / f"movie-{i}.mkv") for i in range(3)]
    conn.execute("UPDATE media SET duration_seconds = ?", (duration,))
    register(conn, concurrency=concurrency)
    pressure = dict(worker_speed_weights="pcnode2=3,local=1", worker_throughput_limits="pcnode2=3")
    # Three equal jobs stay on the GPU; the fourth gives the CPU work.
    assert claim(conn, **pressure) is None
    ids.append(queued(conn, tmp_path / "movie-3.mkv"))
    conn.execute("UPDATE media SET duration_seconds = ? WHERE id = ?", (duration, ids[3]))
    conn.commit()
    if cpu_claims_first:
        assert claim(conn, **pressure)["media_id"] == ids[3]
    active = [claim(conn, "pcnode2", **pressure) for _ in range(min(3, concurrency))]
    assert [job["media_id"] for job in active] == ids[:len(active)]
    if not cpu_claims_first:
        assert claim(conn, **pressure)["media_id"] == ids[3]
    # Reserved backlog waits for a real GPU slot, without changing the 3:1 split.
    assigned = [job["media_id"] for job in active]
    assert claim(conn, "pcnode2", **pressure) is None
    while active:
        job = active.pop(0)
        assert complete_job(conn, job["media_id"], worker_id="pcnode2", lease_token=job["lease_token"])
        following = claim(conn, "pcnode2", **pressure)
        if following:
            assigned.append(following["media_id"])
            active.append(following)
    assert assigned == ids[:3]
    assert [get_job(conn, mid)["worker_id"] for mid in ids] == ["pcnode2"] * 3 + ["local"]


def test_gpu_busy_does_not_immediately_spill_small_backlog_to_cpu(tmp_path):
    conn = memory_db()
    ids = [queued(conn, tmp_path / f"movie-{i}.mkv") for i in range(2)]
    register(conn)
    weights = "pcnode2=2.4,local=1"
    assert claim(conn, "pcnode2", worker_speed_weights=weights)["media_id"] == ids[0]
    assert claim(conn, worker_speed_weights=weights) is None
    conn.execute("UPDATE conversion_workers SET status = 'draining'")
    conn.commit()
    assert claim(conn, worker_speed_weights=weights)["media_id"] == ids[1]


def test_pressure_accounts_for_remaining_duration_and_concurrency(tmp_path):
    conn = memory_db()
    long = queued(conn, tmp_path / "long.mkv")
    short = queued(conn, tmp_path / "short.mkv")
    conn.execute("UPDATE media SET duration_seconds = 3000 WHERE id = ?", (long,))
    conn.execute("UPDATE media SET duration_seconds = 300 WHERE id = ?", (short,))
    register(conn)
    weights = "pcnode2=2.4,local=1"
    assert claim(conn, "pcnode2", worker_speed_weights=weights)["media_id"] == long
    # Near completion, GPU has room soon despite the long source duration.
    conn.execute('UPDATE playback_conversion_jobs SET progress = ? WHERE media_id = ?', ('{"percent":99}', long))
    conn.commit()
    assert claim(conn, worker_speed_weights=weights) is None
    # Early in the same long job, CPU can finish the short one sooner.
    conn.execute('UPDATE playback_conversion_jobs SET progress = NULL WHERE media_id = ?', (long,))
    conn.commit()
    register(conn, concurrency=2)
    assert claim(conn, worker_speed_weights=weights) is None  # Free GPU slot.
    register(conn, concurrency=1)
    assert claim(conn, worker_speed_weights=weights)["media_id"] == short


def test_video_speed_advantage_does_not_apply_to_known_remux(tmp_path):
    conn = memory_db()
    first = queued(conn, tmp_path / "first.mkv")
    second = queued(conn, tmp_path / "second.mkv")
    conn.execute('UPDATE media SET processing_plan = ?', ('{"hls":{"video":{"action":"copy"}}}',))
    register(conn)
    weights = "pcnode2=20,local=1"
    assert claim(conn, "pcnode2", worker_speed_weights=weights)["media_id"] == first
    assert claim(conn, worker_speed_weights=weights)["media_id"] == second


@pytest.mark.parametrize("weights", ["pcnode2=0", "pcnode2=-1", "pcnode2=nan", "pcnode2=inf", "pcnode2=fast", "=2"])
def test_invalid_speed_weights_fail_configuration(weights):
    with pytest.raises(ValueError, match="Worker speed weights"):
        Settings(worker_speed_weights=weights)


def test_local_worker_can_reach_cpu_job_behind_deferred_gpu_jobs(tmp_path, monkeypatch):
    import queue
    import sqlite3

    settings = Settings(data_dir=tmp_path / "data", worker_priority_order="pcnode2,local",
                        worker_speed_weights="pcnode2=2.4,local=1")
    settings.data_dir.mkdir()
    conn = sqlite3.connect(settings.db_path)
    conn.row_factory = sqlite3.Row
    from hometv.database import SCHEMA
    conn.executescript(SCHEMA)
    ids = [queued(conn, tmp_path / f"movie-{i}.mkv") for i in range(3)]
    register(conn)
    rows = list(conn.execute("SELECT * FROM media ORDER BY id"))
    completed = []
    class StopWorker(BaseException):
        pass
    class TestQueue(queue.PriorityQueue):
        def get(self, *args, **kwargs):
            if completed:
                raise StopWorker()
            return super().get(*args, **kwargs)
    work = TestQueue()
    for i, row in enumerate(rows):
        work.put((5, i, row["id"], row, str(row["id"])))
    monkeypatch.setattr(app_module, "settings", settings)
    monkeypatch.setattr(app_module, "PLAYBACK_CONVERSION_QUEUE", work)
    monkeypatch.setattr(app_module, "PLAYBACK_CONVERSION_JOBS", {i: {"status": "queued"} for i in ids})
    monkeypatch.setattr(app_module, "PLAYBACK_CONVERSION_QUEUE_TOKENS", {i: str(i) for i in ids})
    monkeypatch.setattr(app_module, "PLAYBACK_CONVERSION_QUEUE_PRIORITIES", {i: 5 for i in ids})
    monkeypatch.setattr(app_module, "optimize_playback_row", lambda row: completed.append(row["id"]))
    with pytest.raises(StopWorker):
        app_module.playback_conversion_worker()
    assert completed == [ids[2]]
    assert work.qsize() == 2
    assert get_job(conn, ids[0])["status"] == "queued"
    assert get_job(conn, ids[2])["status"] == "ready"
    conn.close()


@pytest.mark.parametrize("codec,pixel_format,expected", [
    ("hevc", "yuv420p10le", True),
    ("hevc", "yuv420p", True),
    ("h264", "yuv420p", True),
    ("h264", "yuv420p10le", False),
    ("av1", "yuv420p10le", False),
])
def test_auto_gpu_decode_keeps_supported_frames_on_gpu(tmp_path, monkeypatch, codec, pixel_format, expected):
    manager = HlsManager(Settings(data_dir=tmp_path, hls_video_encoder="h264_nvenc", hls_hardware_decode="auto"))
    commands = []
    monkeypatch.setattr(manager, "_run_ffmpeg", lambda media_id, command, log: commands.append(command))
    manager._package_video(1, Path("movie.mkv"), tmp_path,
                           {"source_index": 0, "action": "transcode", "codec": codec, "pixel_format": pixel_format})
    command = commands[0]
    assert ("-hwaccel" in command) is expected
    assert ("scale_cuda=format=yuv420p" in command) is expected
    assert command[command.index("-pix_fmt") + 1] == ("cuda" if expected else "yuv420p")


@pytest.mark.parametrize("probe", ["encode", "decode"])
def test_gpu_preflight_supports_encoders_with_larger_minimum_frames(monkeypatch, probe):
    from hometv.worker import select_hardware_decode

    def run(args, **kwargs):
        source = args[args.index("-i") + 1]
        if source.startswith("color=size="):
            width, height = map(int, source.split("size=", 1)[1].split(":")[0].split("x"))
            if width < 256 or height < 256:
                raise subprocess.CalledProcessError(1, args, stderr=b"Frame Dimension less than the minimum supported value")
        return subprocess.CompletedProcess(args, 0, b"encoded frames", b"")

    monkeypatch.setattr("hometv.worker.subprocess.run", run)
    if probe == "encode":
        assert select_video_encoder("nvenc") == "h264_nvenc"
    else:
        assert select_hardware_decode("cuda", "h264_nvenc") == "cuda"


def test_hardware_decode_preflight_auto_fallback_and_required_failure(monkeypatch):
    from hometv.worker import select_hardware_decode
    def fail(*args, **kwargs):
        raise subprocess.CalledProcessError(1, args[0], stderr=b"CUDA unavailable")
    monkeypatch.setattr("hometv.worker.subprocess.run", fail)
    assert select_hardware_decode("auto", "h264_nvenc") == "cpu"
    assert select_hardware_decode("auto", "libx264") == "cpu"
    with pytest.raises(RuntimeError, match="CUDA unavailable"):
        select_hardware_decode("cuda", "h264_nvenc")


def test_separate_cpu_and_gpu_pools_on_one_host_can_claim_independently(tmp_path):
    conn = memory_db()
    ids = [queued(conn, tmp_path / f"movie-{i}.mkv") for i in range(6)]
    register(conn, concurrency=2)
    register(conn, name="pcnode2-cpu")
    kwargs = dict(worker_speed_weights="pcnode2=2,pcnode2-cpu=1,local=1")
    gpu1 = claim(conn, "pcnode2", **kwargs)
    gpu2 = claim(conn, "pcnode2", **kwargs)
    cpu = claim(conn, "pcnode2-cpu", **kwargs)
    assert gpu1 and gpu2 and cpu
    assert len({gpu1["media_id"], gpu2["media_id"], cpu["media_id"]}) == 3
    assert claim(conn, "pcnode2", **kwargs) is None
    assert claim(conn, "pcnode2-cpu", **kwargs) is None


def test_pressure_accounts_for_source_resolution(tmp_path):
    conn = memory_db()
    first = queued(conn, tmp_path / "4k.mkv")
    second = queued(conn, tmp_path / "1080p.mkv")
    conn.execute("UPDATE media SET width = 3840, height = 2160 WHERE id = ?", (first,))
    conn.execute("UPDATE media SET width = 1920, height = 1080 WHERE id = ?", (second,))
    register(conn)
    kwargs = dict(worker_speed_weights="pcnode2=2.4,local=1")
    assert claim(conn, "pcnode2", **kwargs)["media_id"] == first
    assert claim(conn, **kwargs)["media_id"] == second


def test_shared_gpu_throughput_cap_prevents_multiplying_capacity_by_sessions(tmp_path):
    conn = memory_db()
    ids = [queued(conn, tmp_path / f"movie-{i}.mkv") for i in range(8)]
    register(conn, concurrency=4)
    kwargs = dict(worker_speed_weights="pcnode2=3.2,local=1", worker_throughput_limits="pcnode2=3.3")
    # Four NVENC sessions share ~3.3 CPU-workers worth of throughput, not 4*3.2.
    assert claim(conn, **kwargs)["media_id"] == ids[3]
    assert [claim(conn, "pcnode2", **kwargs)["media_id"] for _ in range(4)] == [*ids[:3], ids[4]]
    assert claim(conn, "pcnode2", **kwargs) is None
