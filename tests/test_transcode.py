from __future__ import annotations

from pathlib import Path

from hometv.transcode import HlsManager


class DummySettings:
    def __init__(self, transcode_dir: Path):
        self.transcode_dir = transcode_dir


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
    assert (1, 0, 0) not in manager.processes
    assert (1, 0, 120) in manager.processes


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
    manifest.write_text("#EXTM3U\n#EXT-X-ENDLIST\n")

    def fake_popen(*args, **kwargs):
        raise AssertionError("complete HLS manifests should be reused")

    monkeypatch.setattr("hometv.transcode.subprocess.Popen", fake_popen)

    result = manager.start(3, Path("/media/show.mkv"), audio_track=1, start_seconds=45)

    assert result["status"] == "ready"
    assert result["ready"] is True
