from __future__ import annotations

import subprocess
import time
from pathlib import Path

from .config import Settings


class HlsManager:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.processes: dict[int, subprocess.Popen[bytes]] = {}

    def job_dir(self, media_id: int) -> Path:
        return self.settings.transcode_dir / str(media_id)

    def manifest_path(self, media_id: int) -> Path:
        return self.job_dir(media_id) / "index.m3u8"

    def start(self, media_id: int, source: Path) -> dict[str, str | int | bool]:
        job_dir = self.job_dir(media_id)
        job_dir.mkdir(parents=True, exist_ok=True)
        manifest = self.manifest_path(media_id)
        proc = self.processes.get(media_id)
        if proc and proc.poll() is None:
            return {"media_id": media_id, "status": "running", "ready": manifest.exists()}
        if manifest.exists():
            return {"media_id": media_id, "status": "ready", "ready": True}

        log_path = job_dir / "ffmpeg.log"
        segment_pattern = str(job_dir / "seg%05d.ts")
        cmd = [
            "ffmpeg",
            "-hide_banner",
            "-nostdin",
            "-y",
            "-i",
            str(source),
            "-map",
            "0:v:0",
            "-map",
            "0:a:0?",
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
        self.processes[media_id] = proc
        return {"media_id": media_id, "status": "started", "ready": manifest.exists()}

    def wait_for_manifest(self, media_id: int, seconds: float = 5.0) -> bool:
        deadline = time.monotonic() + seconds
        manifest = self.manifest_path(media_id)
        while time.monotonic() < deadline:
            if manifest.exists():
                return True
            time.sleep(0.25)
        return manifest.exists()
