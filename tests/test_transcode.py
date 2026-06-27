from __future__ import annotations

import json
import shutil
import subprocess
import struct
from pathlib import Path

import pytest

from hometv.transcode import HlsManager


class DummySettings:
    def __init__(self, transcode_dir: Path):
        self.transcode_dir = transcode_dir
        self.playback_ffmpeg_threads = 2
        self.playback_fast_remux_enabled = True


class FakeProcess:
    def __init__(self) -> None:
        self.terminated = False
        self.killed = False

    def poll(self):
        return None if not self.terminated and not self.killed else 0

    def terminate(self) -> None:
        self.terminated = True

    def kill(self) -> None:
        self.killed = True

    def wait(self, timeout=None):
        return 0


def test_hls_start_stops_previous_session_for_same_media_and_audio(tmp_path, monkeypatch) -> None:
    manager = HlsManager(DummySettings(tmp_path))  # type: ignore[arg-type]
    processes: list[FakeProcess] = []

    def fake_popen(*args, **kwargs):
        process = FakeProcess()
        processes.append(process)
        return process

    monkeypatch.setattr("hometv.transcode.subprocess.Popen", fake_popen)

    first = manager.start(1, Path("/media/show.mkv"), audio_track=0, start_seconds=0)
    second = manager.start(1, Path("/media/show.mkv"), audio_track=0, start_seconds=120)

    assert first["status"] == "started"
    assert second["status"] == "started"
    assert len(processes) == 2
    assert processes[0].terminated
    assert not processes[1].terminated
    assert (1, 0, 0, "event") not in manager.processes
    assert (1, 0, 120, "event") in manager.processes


def test_hls_vod_cache_isolated_from_event_sessions(tmp_path, monkeypatch) -> None:
    manager = HlsManager(DummySettings(tmp_path))  # type: ignore[arg-type]
    processes: list[FakeProcess] = []

    def fake_popen(*args, **kwargs):
        process = FakeProcess()
        processes.append(process)
        return process

    monkeypatch.setattr("hometv.transcode.subprocess.Popen", fake_popen)

    vod = manager.start(7, Path("/media/show.mkv"), audio_track=0, start_seconds=0, vod=True)
    event = manager.start(7, Path("/media/show.mkv"), audio_track=0, start_seconds=180)

    assert vod["status"] == "started"
    assert event["status"] == "started"
    assert manager.manifest_path(7, vod=True).parent.name == "optimized"
    assert manager.manifest_path(7).parent.name == "7"
    assert not processes[0].terminated
    assert (7, 0, 0, "vod") in manager.processes
    assert (7, 0, 180, "event") in manager.processes


def test_hls_start_restarts_stale_incomplete_manifest(tmp_path, monkeypatch) -> None:
    manager = HlsManager(DummySettings(tmp_path))  # type: ignore[arg-type]
    manifest = manager.manifest_path(2, audio_track=0, start_seconds=30)
    manifest.parent.mkdir(parents=True)
    manifest.write_text("#EXTM3U\n#EXT-X-TARGETDURATION:6\n")
    stale_segment = manifest.parent / "seg00000.ts"
    stale_segment.write_bytes(b"old")

    spawned: list[FakeProcess] = []

    def fake_popen(*args, **kwargs):
        process = FakeProcess()
        spawned.append(process)
        return process

    monkeypatch.setattr("hometv.transcode.subprocess.Popen", fake_popen)

    result = manager.start(2, Path("/media/show.mkv"), audio_track=0, start_seconds=30)

    assert result["status"] == "started"
    assert len(spawned) == 1
    assert not stale_segment.exists()


def test_hls_start_reuses_complete_manifest(tmp_path, monkeypatch) -> None:
    manager = HlsManager(DummySettings(tmp_path))  # type: ignore[arg-type]
    manifest = manager.manifest_path(3, audio_track=1, start_seconds=45)
    manifest.parent.mkdir(parents=True)
    manifest.write_text("#EXTM3U\n#EXT-X-MAP:URI=\"init.mp4\"\n#EXTINF:6.0,\nseg00000.m4s\n#EXT-X-ENDLIST\n")
    (manifest.parent / "init.mp4").write_bytes(b"init")
    (manifest.parent / "seg00000.m4s").write_bytes(b"segment")

    def fake_popen(*args, **kwargs):
        raise AssertionError("complete HLS manifests should be reused")

    monkeypatch.setattr("hometv.transcode.subprocess.Popen", fake_popen)

    result = manager.start(3, Path("/media/show.mkv"), audio_track=1, start_seconds=45)

    assert result["status"] == "ready"
    assert result["ready"] is True


def test_hls_start_restarts_complete_but_short_manifest(tmp_path, monkeypatch) -> None:
    manager = HlsManager(DummySettings(tmp_path))  # type: ignore[arg-type]
    manifest = manager.manifest_path(4, audio_track=0, start_seconds=0)
    manifest.parent.mkdir(parents=True)
    manifest.write_text(
        "\n".join(
            [
                "#EXTM3U",
                "#EXT-X-TARGETDURATION:10",
                "#EXT-X-MAP:URI=\"init.mp4\"",
                "#EXTINF:10.0,",
                "seg00000.m4s",
                "#EXT-X-ENDLIST",
            ]
        )
    )
    stale_init = manifest.parent / "init.mp4"
    stale_init.write_bytes(b"init")
    stale_segment = manifest.parent / "seg00000.m4s"
    stale_segment.write_bytes(b"partial")
    spawned: list[FakeProcess] = []

    def fake_popen(*args, **kwargs):
        process = FakeProcess()
        spawned.append(process)
        return process

    monkeypatch.setattr("hometv.transcode.subprocess.Popen", fake_popen)

    result = manager.start(4, Path("/media/show.mkv"), expected_duration_seconds=600)

    assert result["status"] == "started"
    assert len(spawned) == 1
    assert not stale_init.exists()
    assert not stale_segment.exists()


def test_hls_vod_fast_remux_copies_browser_safe_h264_video(tmp_path, monkeypatch) -> None:
    manager = HlsManager(DummySettings(tmp_path))  # type: ignore[arg-type]
    commands: list[list[str]] = []

    def fake_run(*args, **kwargs):
        return subprocess.CompletedProcess(
            args[0],
            0,
            stdout=json.dumps(
                {
                    "streams": [
                        {
                            "codec_type": "video",
                            "codec_name": "h264",
                            "pix_fmt": "yuv420p",
                            "profile": "High",
                            "bits_per_raw_sample": "8",
                        },
                        {"codec_type": "audio", "codec_name": "ac3"},
                    ]
                }
            ),
            stderr="",
        )

    def fake_popen(cmd, *args, **kwargs):
        commands.append(cmd)
        return FakeProcess()

    monkeypatch.setattr("hometv.transcode.subprocess.run", fake_run)
    monkeypatch.setattr("hometv.transcode.subprocess.Popen", fake_popen)

    result = manager.start(20, Path("/media/h264-ac3.mkv"), expected_duration_seconds=120, vod=True)

    assert result["status"] == "started"
    assert result["mode"] == "fast_remux"
    cmd = commands[0]
    assert cmd[cmd.index("-c:v") + 1] == "copy"
    assert cmd[cmd.index("-c:a") + 1] == "aac"
    assert "libx264" not in cmd
    assert "-vf" not in cmd


def test_hls_vod_transcodes_unsafe_h264_10_bit_video(tmp_path, monkeypatch) -> None:
    manager = HlsManager(DummySettings(tmp_path))  # type: ignore[arg-type]
    commands: list[list[str]] = []

    def fake_run(*args, **kwargs):
        return subprocess.CompletedProcess(
            args[0],
            0,
            stdout=json.dumps(
                {
                    "streams": [
                        {
                            "codec_type": "video",
                            "codec_name": "h264",
                            "pix_fmt": "yuv420p10le",
                            "profile": "High 10",
                            "bits_per_raw_sample": "10",
                        },
                        {"codec_type": "audio", "codec_name": "aac"},
                    ]
                }
            ),
            stderr="",
        )

    def fake_popen(cmd, *args, **kwargs):
        commands.append(cmd)
        return FakeProcess()

    monkeypatch.setattr("hometv.transcode.subprocess.run", fake_run)
    monkeypatch.setattr("hometv.transcode.subprocess.Popen", fake_popen)

    result = manager.start(21, Path("/media/high10.mkv"), expected_duration_seconds=120, vod=True)

    assert result["status"] == "started"
    assert result["mode"] == "transcode"
    cmd = commands[0]
    assert cmd[cmd.index("-c:v") + 1] == "libx264"
    assert cmd[cmd.index("-c:a") + 1] == "aac"


def test_hls_fast_remuxes_8_bit_h264_and_transcodes_audio(tmp_path) -> None:
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg and ffprobe are required")
    source = tmp_path / "source.mkv"
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=320x180:rate=24:duration=2",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=1000:sample_rate=48000:duration=2",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-profile:v",
            "high",
            "-c:a",
            "ac3",
            "-b:a",
            "192k",
            str(source),
        ],
        check=True,
    )

    manager = HlsManager(DummySettings(tmp_path / "hls"))  # type: ignore[arg-type]
    result = manager.start(9, source, expected_duration_seconds=2, vod=True)
    assert result["status"] == "started"
    assert result["mode"] == "fast_remux"
    proc = manager.processes[(9, 0, 0, "vod")]
    assert proc.wait(timeout=30) == 0
    combined = _combined_segment(manager, 9, 0)

    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(combined)],
        check=True,
        text=True,
        capture_output=True,
    )
    streams = json.loads(probe.stdout)["streams"]
    video = next(stream for stream in streams if stream["codec_type"] == "video")
    audio = next(stream for stream in streams if stream["codec_type"] == "audio")

    assert video["codec_name"] == "h264"
    assert video["pix_fmt"] == "yuv420p"
    assert audio["codec_name"] == "aac"
    assert audio["channels"] == 2


def test_hls_transcodes_10_bit_ac3_mkv_to_browser_safe_h264_aac(tmp_path) -> None:
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg and ffprobe are required")
    source = tmp_path / "source.mkv"
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=320x180:rate=24:duration=2",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=1000:sample_rate=48000:duration=2",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p10le",
            "-profile:v",
            "high10",
            "-c:a",
            "ac3",
            "-b:a",
            "192k",
            str(source),
        ],
        check=True,
    )

    manager = HlsManager(DummySettings(tmp_path / "hls"))  # type: ignore[arg-type]
    result = manager.start(10, source, expected_duration_seconds=2, vod=True)
    assert result["status"] == "started"
    proc = manager.processes[(10, 0, 0, "vod")]
    assert proc.wait(timeout=30) == 0
    segment = manager.job_dir(10, vod=True).joinpath("seg00000.m4s")
    init = manager.job_dir(10, vod=True).joinpath("init.mp4")
    assert segment.exists()
    assert init.exists()
    assert "#EXT-X-PLAYLIST-TYPE:VOD" in manager.manifest_path(10, vod=True).read_text()
    combined = manager.job_dir(10, vod=True).joinpath("probe.mp4")
    combined.write_bytes(init.read_bytes() + segment.read_bytes())

    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(combined)],
        check=True,
        text=True,
        capture_output=True,
    )
    streams = json.loads(probe.stdout)["streams"]
    video = next(stream for stream in streams if stream["codec_type"] == "video")
    audio = next(stream for stream in streams if stream["codec_type"] == "audio")

    assert video["codec_name"] == "h264"
    assert video["pix_fmt"] == "yuv420p"
    assert audio["codec_name"] == "aac"
    assert audio["channels"] == 2


def test_hls_vod_conversion_preserves_selected_audio_track_content(tmp_path) -> None:
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg and ffprobe are required")
    source = tmp_path / "multi-audio.mkv"
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=320x180:rate=24:duration=2",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=48000:duration=2",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=880:sample_rate=48000:duration=2",
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-map",
            "2:a:0",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p10le",
            "-profile:v",
            "high10",
            "-c:a",
            "ac3",
            "-b:a",
            "192k",
            "-metadata:s:a:0",
            "language=eng",
            "-metadata:s:a:1",
            "language=pol",
            str(source),
        ],
        check=True,
    )

    manager = HlsManager(DummySettings(tmp_path / "hls"))  # type: ignore[arg-type]
    for audio_track in [0, 1]:
        result = manager.start(11, source, audio_track=audio_track, expected_duration_seconds=2, vod=True)
        assert result["status"] == "started"
        proc = manager.processes[(11, audio_track, 0, "vod")]
        assert proc.wait(timeout=30) == 0

    first_audio = _combined_segment(manager, 11, 0)
    second_audio = _combined_segment(manager, 11, 1)
    assert _audio_frequency(first_audio) == pytest.approx(440, abs=45)
    assert _audio_frequency(second_audio) == pytest.approx(880, abs=70)


def _combined_segment(manager: HlsManager, media_id: int, audio_track: int) -> Path:
    job_dir = manager.job_dir(media_id, audio_track=audio_track, vod=True)
    combined = job_dir / "combined.mp4"
    combined.write_bytes((job_dir / "init.mp4").read_bytes() + (job_dir / "seg00000.m4s").read_bytes())
    return combined


def _audio_frequency(path: Path) -> float:
    sample_rate = 8000
    decoded = subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(path),
            "-map",
            "0:a:0",
            "-t",
            "1.2",
            "-ac",
            "1",
            "-ar",
            str(sample_rate),
            "-f",
            "s16le",
            "-",
        ],
        check=True,
        capture_output=True,
    ).stdout
    samples = struct.unpack(f"<{len(decoded) // 2}h", decoded)
    if len(samples) < 2:
        raise AssertionError("decoded audio did not contain enough samples")
    crossings = 0
    previous = samples[0]
    for sample in samples[1:]:
        if (previous < 0 <= sample) or (previous > 0 >= sample):
            crossings += 1
        if sample != 0:
            previous = sample
    duration = len(samples) / sample_rate
    return crossings / (2 * duration)
