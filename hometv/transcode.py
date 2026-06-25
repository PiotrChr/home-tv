from __future__ import annotations

import subprocess
import time
from pathlib import Path

from .config import Settings


class HlsManager:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.processes: dict[tuple[int, int, int], subprocess.Popen[bytes]] = {}

    def job_dir(self, media_id: int, audio_track: int = 0, start_seconds: int = 0) -> Path:
        start_seconds = max(0, int(start_seconds or 0))
        root = self.settings.transcode_dir / str(media_id)
        if audio_track > 0:
            root = root / f"audio-{audio_track}"
        if start_seconds > 0:
            root = root / f"from-{start_seconds}"
        return root

    def manifest_path(self, media_id: int, audio_track: int = 0, start_seconds: int = 0) -> Path:
        return self.job_dir(media_id, audio_track, start_seconds) / "index.m3u8"

    def start(
        self,
        media_id: int,
        source: Path,
        audio_track: int = 0,
        start_seconds: int = 0,
    ) -> dict[str, str | int | bool]:
        audio_track = max(0, int(audio_track or 0))
        start_seconds = max(0, int(start_seconds or 0))
        key = (media_id, audio_track, start_seconds)
        job_dir = self.job_dir(media_id, audio_track, start_seconds)
        job_dir.mkdir(parents=True, exist_ok=True)
        manifest = self.manifest_path(media_id, audio_track, start_seconds)
        proc = self.processes.get(key)
        if proc and proc.poll() is None:
            return {
                "media_id": media_id,
                "audio_track": audio_track,
                "start_seconds": start_seconds,
                "status": "running",
                "ready": manifest.exists(),
            }
        if manifest.exists():
            return {
                "media_id": media_id,
                "audio_track": audio_track,
                "start_seconds": start_seconds,
                "status": "ready",
                "ready": True,
            }

        log_path = job_dir / "ffmpeg.log"
        segment_pattern = str(job_dir / "seg%05d.ts")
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
            "-hls_playlist_type",
            "event",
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
            "status": "started",
            "ready": manifest.exists(),
        }

    def wait_for_manifest(
        self,
        media_id: int,
        audio_track: int = 0,
        start_seconds: int = 0,
        seconds: float = 5.0,
    ) -> bool:
        deadline = time.monotonic() + seconds
        manifest = self.manifest_path(media_id, audio_track, start_seconds)
        while time.monotonic() < deadline:
            if manifest.exists():
                return True
            time.sleep(0.25)
        return manifest.exists()
