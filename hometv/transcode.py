from __future__ import annotations

import subprocess
import time
from pathlib import Path

from .config import Settings


class HlsManager:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.processes: dict[tuple[int, int, int, str], subprocess.Popen[bytes]] = {}

    def process_key(self, media_id: int, audio_track: int = 0, start_seconds: int = 0, vod: bool = False) -> tuple[int, int, int, str]:
        return (
            int(media_id),
            max(0, int(audio_track or 0)),
            max(0, int(start_seconds or 0)),
            "vod" if vod else "event",
        )

    def _stop_process(self, key: tuple[int, int, int, str], timeout: float = 2.0) -> None:
        proc = self.processes.pop(key, None)
        if not proc or proc.poll() is not None:
            return
        proc.terminate()
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=timeout)

    def _stop_other_sessions(self, media_id: int, audio_track: int, keep_key: tuple[int, int, int, str]) -> None:
        for key, proc in list(self.processes.items()):
            key_media_id, key_audio_track, _, key_kind = key
            if key == keep_key or key_media_id != media_id or key_audio_track != audio_track or key_kind != keep_key[3]:
                continue
            if proc.poll() is None:
                self._stop_process(key)
            else:
                self.processes.pop(key, None)

    def _manifest_complete(self, manifest: Path) -> bool:
        try:
            return "#EXT-X-ENDLIST" in manifest.read_text(errors="ignore")
        except OSError:
            return False

    def _manifest_is_vod(self, manifest: Path) -> bool:
        try:
            return "#EXT-X-PLAYLIST-TYPE:VOD" in manifest.read_text(errors="ignore")
        except OSError:
            return False

    def _manifest_duration_seconds(self, manifest: Path) -> float:
        try:
            lines = manifest.read_text(errors="ignore").splitlines()
        except OSError:
            return 0.0
        duration = 0.0
        for line in lines:
            if not line.startswith("#EXTINF:"):
                continue
            value = line.removeprefix("#EXTINF:").split(",", 1)[0]
            try:
                duration += float(value)
            except ValueError:
                continue
        return duration

    def _manifest_is_reusable(
        self,
        manifest: Path,
        start_seconds: int,
        expected_duration_seconds: float | None = None,
        require_vod: bool = False,
    ) -> bool:
        if not manifest.exists() or not self._manifest_complete(manifest):
            return False
        if require_vod and not self._manifest_is_vod(manifest):
            return False
        if expected_duration_seconds is None or expected_duration_seconds <= 0:
            return True
        remaining = max(0.0, float(expected_duration_seconds) - float(start_seconds))
        if remaining <= 15:
            return True
        return self._manifest_duration_seconds(manifest) >= remaining - 15

    def _discard_stale_manifest(
        self,
        manifest: Path,
        key: tuple[int, int, int, str],
        expected_duration_seconds: float | None = None,
        require_vod: bool = False,
    ) -> None:
        proc = self.processes.get(key)
        if proc and proc.poll() is None:
            return
        self.processes.pop(key, None)
        if manifest.exists() and not self._manifest_is_reusable(manifest, key[2], expected_duration_seconds, require_vod):
            for child in manifest.parent.iterdir():
                if child.is_file() and (child.name == "index.m3u8" or child.name == "ffmpeg.log" or child.name.startswith("seg")):
                    child.unlink(missing_ok=True)

    def job_dir(self, media_id: int, audio_track: int = 0, start_seconds: int = 0, vod: bool = False) -> Path:
        start_seconds = max(0, int(start_seconds or 0))
        root = self.settings.transcode_dir / str(media_id)
        if audio_track > 0:
            root = root / f"audio-{audio_track}"
        if vod:
            root = root / "optimized"
        if start_seconds > 0:
            root = root / f"from-{start_seconds}"
        return root

    def manifest_path(self, media_id: int, audio_track: int = 0, start_seconds: int = 0, vod: bool = False) -> Path:
        return self.job_dir(media_id, audio_track, start_seconds, vod=vod) / "index.m3u8"

    def manifest_ready(
        self,
        media_id: int,
        audio_track: int = 0,
        start_seconds: int = 0,
        expected_duration_seconds: float | None = None,
        require_vod: bool = False,
    ) -> bool:
        return self._manifest_is_reusable(
            self.manifest_path(media_id, audio_track, start_seconds, vod=require_vod),
            start_seconds,
            expected_duration_seconds,
            require_vod,
        )

    def start(
        self,
        media_id: int,
        source: Path,
        audio_track: int = 0,
        start_seconds: int = 0,
        expected_duration_seconds: float | None = None,
        vod: bool = False,
    ) -> dict[str, str | int | bool]:
        audio_track = max(0, int(audio_track or 0))
        start_seconds = max(0, int(start_seconds or 0))
        key = self.process_key(media_id, audio_track, start_seconds, vod=vod)
        job_dir = self.job_dir(media_id, audio_track, start_seconds, vod=vod)
        job_dir.mkdir(parents=True, exist_ok=True)
        manifest = self.manifest_path(media_id, audio_track, start_seconds, vod=vod)
        self._stop_other_sessions(media_id, audio_track, key)
        self._discard_stale_manifest(manifest, key, expected_duration_seconds, require_vod=vod)
        job_dir.mkdir(parents=True, exist_ok=True)
        proc = self.processes.get(key)
        if proc and proc.poll() is None:
            return {
                "media_id": media_id,
                "audio_track": audio_track,
                "start_seconds": start_seconds,
                "optimized": vod,
                "status": "running",
                "ready": manifest.exists(),
            }
        if manifest.exists():
            return {
                "media_id": media_id,
                "audio_track": audio_track,
                "start_seconds": start_seconds,
                "optimized": vod,
                "status": "ready",
                "ready": True,
            }

        log_path = job_dir / "ffmpeg.log"
        segment_pattern = str(job_dir / "seg%05d.ts")
        playlist_type = "vod" if vod else "event"
        cmd = [
            "ffmpeg",
            "-hide_banner",
            "-nostdin",
            "-y",
            *(
                [
                    "-ss",
                    str(start_seconds),
                ]
                if start_seconds > 0
                else []
            ),
            "-i",
            str(source),
            "-map",
            "0:v:0",
            "-map",
            f"0:a:{audio_track}?",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "23",
            "-pix_fmt",
            "yuv420p",
            "-profile:v",
            "high",
            "-force_key_frames",
            "expr:gte(t,n_forced*6)",
            "-c:a",
            "aac",
            "-ac",
            "2",
            "-threads",
            "2",
            "-f",
            "hls",
            "-hls_time",
            "6",
            "-hls_flags",
            "independent_segments+temp_file",
            "-hls_playlist_type",
            playlist_type,
            "-hls_segment_filename",
            segment_pattern,
            str(manifest),
        ]
        log = log_path.open("ab")
        proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT)
        log.close()
        self.processes[key] = proc
        return {
            "media_id": media_id,
            "audio_track": audio_track,
            "start_seconds": start_seconds,
            "optimized": vod,
            "status": "started",
            "ready": manifest.exists(),
        }

    def wait_for_manifest(
        self,
        media_id: int,
        audio_track: int = 0,
        start_seconds: int = 0,
        seconds: float = 5.0,
        vod: bool = False,
    ) -> bool:
        deadline = time.monotonic() + seconds
        manifest = self.manifest_path(media_id, audio_track, start_seconds, vod=vod)
        while time.monotonic() < deadline:
            if manifest.exists():
                return True
            time.sleep(0.25)
        return manifest.exists()
