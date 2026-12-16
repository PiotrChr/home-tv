from __future__ import annotations

import argparse
import copy
import json
import os
import re
import ssl
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath
from typing import Any

import httpx

from .config import Settings
from . import __version__ as APP_VERSION
from .transcode import HlsManager
from .worker_protocol import WORKER_PROTOCOL_VERSION, read_volume_identity


class LeaseLost(RuntimeError):
    pass


SMB_MTIME_TOLERANCE_NS = 1_000
SMB_SHORT_NAME = re.compile(
    r"^[A-Z0-9_]{1,6}~[A-Z0-9](?:\.[A-Z0-9]{1,3})?$",
    re.IGNORECASE,
)
REMOTE_STAGING_ID = re.compile(r"[0-9a-f]{40}")


class DrainSignalHandler:
    def __init__(
        self,
        stop: threading.Event,
        *,
        force: threading.Event | None = None,
        on_force: Any = None,
        drain_timeout: float = 0,
    ) -> None:
        self.stop = stop
        self.force = force
        self.on_force = on_force
        self.drain_timeout = max(0.0, float(drain_timeout))
        self.received_signal: int | None = None
        self.timer: threading.Timer | None = None

    def __call__(self, signum: int, _frame: Any) -> None:
        if self.received_signal is None:
            self.received_signal = signum
            self.stop.set()
            if self.drain_timeout and self.on_force:
                self.timer = threading.Timer(self.drain_timeout, self.on_force)
                self.timer.daemon = True
                self.timer.start()
            return
        if self.force:
            self.force.set()
        if self.on_force:
            self.on_force()


def install_drain_signal_handlers(
    stop: threading.Event,
    *,
    force: threading.Event | None = None,
    on_force: Any = None,
    drain_timeout: float = 0,
) -> tuple[DrainSignalHandler, dict[signal.Signals, Any]]:
    handler = DrainSignalHandler(
        stop,
        force=force,
        on_force=on_force,
        drain_timeout=drain_timeout,
    )
    previous: dict[signal.Signals, Any] = {}
    for signum in (signal.SIGINT, signal.SIGTERM):
        previous[signum] = signal.signal(signum, handler)
    return handler, previous


def restore_signal_handlers(previous: dict[signal.Signals, Any]) -> None:
    for signum, handler in previous.items():
        signal.signal(signum, handler)


def parse_path_mapping(value: str) -> tuple[str, Path]:
    server, separator, local = value.partition("=")
    server = server.strip().rstrip("/") or "/"
    if not separator or not server.startswith("/") or not local.strip():
        raise argparse.ArgumentTypeError("path mappings must use /server/prefix=/local/path")
    return server, Path(local.strip()).expanduser().resolve()


def map_server_path(path: str, mappings: list[tuple[str, Path]]) -> Path:
    selected = str(PurePosixPath(path))
    for server, local in sorted(mappings, key=lambda item: len(item[0]), reverse=True):
        if selected == server:
            return local
        prefix = server.rstrip("/") + "/"
        if selected.startswith(prefix):
            relative = selected[len(prefix) :]
            return local.joinpath(*PurePosixPath(relative).parts)
    raise ValueError(f"No local path mapping covers {path}")


def default_path_mappings() -> list[tuple[str, Path]]:
    return [
        ("/data", Path("/Volumes/fast/home-tv")),
        ("/data/movies", Path("/Volumes/fast/Movies")),
        ("/data/tv", Path("/Volumes/fast/TV")),
        ("/data/music", Path("/Volumes/fast/Music")),
        ("/downloads", Path("/Volumes/bulk1/downloads")),
        ("/subtitles", Path("/Volumes/fast/home-tv/subtitles")),
    ]


def environment_path_mappings() -> list[tuple[str, Path]]:
    raw = os.getenv("HOME_TV_WORKER_MAPS", "").strip()
    if not raw:
        return []
    return [parse_path_mapping(value) for value in raw.split(";") if value.strip()]


def _identity_values(identity: dict[str, Any] | None) -> tuple[int, int] | None:
    if not isinstance(identity, dict):
        return None
    try:
        size = int(identity["size"])
        mtime_ns = int(identity["mtime_ns"])
    except (KeyError, TypeError, ValueError):
        return None
    if size < 0 or mtime_ns < 0:
        return None
    return size, mtime_ns


def _identity_matches(path: Path, identity: tuple[int, int]) -> bool:
    try:
        stat = path.stat()
    except OSError:
        return False
    expected_size, expected_mtime_ns = identity
    return (
        stat.st_size == expected_size
        and abs(stat.st_mtime_ns - expected_mtime_ns) <= SMB_MTIME_TOLERANCE_NS
    )


def _validate_package_root(root: Path) -> None:
    try:
        root_mode = root.lstat().st_mode
    except OSError as exc:
        raise FileNotFoundError(f"HLS package does not exist: {root}") from exc
    if stat.S_ISLNK(root_mode) or not stat.S_ISDIR(root_mode):
        raise ValueError(f"HLS package root must be a real directory: {root}")


def _copy_open_package_file(source_fd: int, destination: Path, mode: int) -> None:
    with os.fdopen(os.dup(source_fd), "rb") as source_file:
        with destination.open("xb") as destination_file:
            shutil.copyfileobj(source_file, destination_file, length=1024 * 1024)
    os.chmod(destination, stat.S_IMODE(mode), follow_symlinks=False)


def _copy_open_package_directory(source_fd: int, destination: Path) -> None:
    for name in sorted(os.listdir(source_fd)):
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        entry_fd = os.open(name, flags, dir_fd=source_fd)
        try:
            entry_stat = os.fstat(entry_fd)
            target = destination / name
            if stat.S_ISDIR(entry_stat.st_mode):
                target.mkdir(mode=stat.S_IMODE(entry_stat.st_mode))
                _copy_open_package_directory(entry_fd, target)
                os.chmod(target, stat.S_IMODE(entry_stat.st_mode), follow_symlinks=False)
            elif stat.S_ISREG(entry_stat.st_mode):
                _copy_open_package_file(entry_fd, target, entry_stat.st_mode)
            else:
                raise ValueError(
                    f"HLS packages may contain only directories and regular files: {name}"
                )
        finally:
            os.close(entry_fd)


def _copy_package_tree(source: Path, destination: Path) -> None:
    _validate_package_root(source)
    flags = (
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    source_fd = os.open(source, flags)
    try:
        source_stat = os.fstat(source_fd)
        if not stat.S_ISDIR(source_stat.st_mode):
            raise ValueError(f"HLS package root must be a real directory: {source}")
        destination.mkdir(mode=stat.S_IMODE(source_stat.st_mode))
        _copy_open_package_directory(source_fd, destination)
        os.chmod(destination, stat.S_IMODE(source_stat.st_mode), follow_symlinks=False)
    finally:
        os.close(source_fd)


def resolve_mapped_file(
    server_path: str,
    mappings: list[tuple[str, Path]],
    identity: dict[str, Any] | None,
) -> Path:
    """Resolve a canonical server file on a worker without guessing by title.

    Some SMB clients expose overlong directory entries only through Samba's
    opaque 8.3 aliases.  When the canonical mapped name is absent, a unique
    alias in the same (canonically resolved) directory may be selected using
    the server's size and mtime identity.  We deliberately do not recurse,
    search the share, or consider ordinary sibling names: absent or ambiguous
    identity evidence is safer to reject than to transcode the wrong file.
    """

    mapped = map_server_path(server_path, mappings)
    expected = _identity_values(identity)
    if mapped.is_file():
        if expected is not None and not _identity_matches(mapped, expected):
            raise RuntimeError(f"Mapped file identity differs from the server's source: {mapped}")
        return mapped

    parent = mapped.parent
    if expected is None or not parent.is_dir():
        raise FileNotFoundError(f"Mapped media source does not exist: {mapped}")

    try:
        matches = [
            candidate
            for candidate in parent.iterdir()
            if SMB_SHORT_NAME.fullmatch(candidate.name)
            and not candidate.is_symlink()
            and candidate.is_file()
            and _identity_matches(candidate, expected)
        ]
    except OSError as exc:
        raise FileNotFoundError(
            f"Could not inspect mapped media directory for {mapped}: {exc}"
        ) from exc

    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        names = ", ".join(sorted(candidate.name for candidate in matches))
        raise RuntimeError(f"Mapped media source has ambiguous SMB aliases in {parent}: {names}")
    raise FileNotFoundError(
        f"Mapped media source does not exist and no identity-matching SMB alias was found: {mapped}"
    )


def canonicalize_plan(
    local_plan: dict[str, Any],
    *,
    server_source: str,
    sidecar_paths: dict[str, str],
) -> dict[str, Any]:
    plan = copy.deepcopy(local_plan)
    plan["source"]["path"] = server_source
    for subtitle in plan["hls"].get("subtitles", []):
        if not isinstance(subtitle, dict) or not subtitle.get("sidecar"):
            continue
        local_path = str(Path(str(subtitle.get("path") or "")).resolve())
        if local_path not in sidecar_paths:
            raise ValueError(f"No canonical path is known for subtitle {local_path}")
        subtitle["path"] = sidecar_paths[local_path]
    return plan


def canonicalize_probe(probe: dict[str, Any], server_source: str) -> dict[str, Any]:
    canonical = copy.deepcopy(probe)
    format_data = canonical.get("format")
    if isinstance(format_data, dict):
        format_data["filename"] = server_source
    return canonical


def media_tool_version(tool: str) -> str:
    try:
        result = subprocess.run(
            [tool, "-version"],
            check=False,
            text=True,
            capture_output=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"
    return (result.stdout or result.stderr or "unknown").splitlines()[0][:300]


def select_video_encoder(mode: str, *, gpu: int = 0, preset: str = "p4", cq: int = 20) -> str:
    """Check a real encode: an FFmpeg encoder listing does not prove GPU access."""
    if mode == "cpu":
        return "libx264"
    if mode not in {"nvenc", "auto"}:
        raise ValueError(f"Unknown video encoder mode: {mode}")
    try:
        result = subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error",
                # GB10 NVENC rejects the old 128x128 probe as too small.
                "-f", "lavfi", "-i", "color=size=640x480:rate=24",
                "-frames:v", "2", "-an", "-c:v", "h264_nvenc",
                "-gpu", str(gpu), "-preset", preset, "-rc", "vbr",
                "-cq", str(cq), "-b:v", "0", "-pix_fmt", "yuv420p",
                "-f", "null", "-",
            ],
            check=False, text=True, capture_output=True, timeout=30,
        )
        if result.returncode == 0:
            return "h264_nvenc"
        reason = result.stderr[-2000:]
    except (OSError, subprocess.TimeoutExpired) as exc:
        reason = str(exc)
    if mode == "nvenc":
        raise RuntimeError(f"NVENC preflight failed for GPU {gpu}: {reason}")
    print(f"NVENC unavailable; auto mode selected CPU encoding: {reason}", file=sys.stderr)
    return "libx264"


def select_hardware_decode(mode: str, encoder: str, *, gpu: int = 0) -> str:
    if mode == "cpu" or encoder != "h264_nvenc":
        return "cpu"
    if mode not in {"cuda", "auto"}:
        raise ValueError(f"Unknown hardware decode mode: {mode}")
    try:
        encoded = subprocess.run(
            ["ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i", "color=size=640x480:rate=24",
             "-frames:v", "2", "-c:v", "h264_nvenc", "-gpu", str(gpu), "-f", "h264", "pipe:1"],
            capture_output=True, timeout=30, check=True,
        )
        subprocess.run(
            ["ffmpeg", "-v", "error", "-nostdin", "-hwaccel", "cuda", "-hwaccel_device", str(gpu),
             "-hwaccel_output_format", "cuda", "-f", "h264", "-i", "pipe:0",
             "-vf", "scale_cuda=format=yuv420p", "-frames:v", "2", "-c:v", "h264_nvenc",
             "-gpu", str(gpu), "-f", "null", "-"],
            input=encoded.stdout, capture_output=True, timeout=30, check=True,
        )
        return mode
    except (OSError, subprocess.SubprocessError) as exc:
        reason = getattr(exc, "stderr", b"") or str(exc)
        if isinstance(reason, bytes):
            reason = reason.decode("utf-8", errors="replace")
        if mode == "cuda":
            raise RuntimeError(f"CUDA decoding preflight failed: {reason[-2000:]}") from exc
        print(f"CUDA decoding unavailable; using software decoding: {reason[-2000:]}", file=sys.stderr)
        return "cpu"


def load_worker_id(explicit: str | None, identity_file: Path) -> str:
    if explicit and explicit.strip():
        return explicit.strip()
    path = identity_file.expanduser()
    try:
        existing = path.read_text(encoding="utf-8").strip()
    except OSError:
        existing = ""
    if existing:
        return existing
    path.parent.mkdir(parents=True, exist_ok=True)
    identity = f"{socket.gethostname()}-{uuid.uuid4().hex[:16]}"
    temporary = path.with_name(f".{path.name}-{uuid.uuid4().hex}.tmp")
    temporary.write_text(identity + "\n", encoding="utf-8")
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)
    return identity


def read_worker_token(explicit: str, token_file: Path | None) -> str:
    if explicit.strip():
        return explicit.strip()
    if token_file:
        try:
            return token_file.expanduser().read_text(encoding="utf-8").strip()
        except OSError:
            return ""
    return ""


class RemoteConversionWorker:
    def __init__(
        self,
        *,
        server_url: str,
        token: str,
        worker_id: str,
        mappings: list[tuple[str, Path]],
        publish_root: Path,
        scratch_root: Path,
        insecure: bool = False,
        ca_file: Path | None = None,
        concurrency: int = 1,
        ffmpeg_threads: int = 1,
        min_free_gb: float = 5.0,
        video_encoder: str = "cpu",
        nvenc_preset: str = "p4",
        nvenc_cq: int = 20,
        nvenc_gpu: int = 0,
        hardware_decode: str = "cpu",
        staging_root: Path | None = None,
    ) -> None:
        self.server_url = server_url.rstrip("/")
        self.worker_id = worker_id
        self.mappings = mappings
        self.publish_root = publish_root.expanduser().resolve()
        self.scratch_root = scratch_root.expanduser().resolve()
        self.staging_root = staging_root.expanduser().resolve() if staging_root else None
        self.concurrency = max(1, int(concurrency))
        self.ffmpeg_threads = max(1, int(ffmpeg_threads))
        self.video_encoder_mode = video_encoder
        self.video_encoder = "libx264"
        self.nvenc_preset = nvenc_preset
        self.nvenc_cq = nvenc_cq
        self.nvenc_gpu = nvenc_gpu
        self.hardware_decode = hardware_decode
        self.min_free_bytes = max(0, int(float(min_free_gb) * 1024 * 1024 * 1024))
        verify: bool | ssl.SSLContext = not insecure
        if ca_file and not insecure:
            verify = ssl.create_default_context(cafile=str(ca_file.expanduser()))
        self.client = httpx.Client(
            base_url=self.server_url,
            headers={"Authorization": f"Bearer {token}"},
            verify=verify,
            timeout=httpx.Timeout(900.0, connect=15.0),
        )
        self.stop = threading.Event()
        self.force = threading.Event()
        self.expected_volume_id: str | None = None
        self.retry_after_seconds = 5.0
        self._active_lock = threading.Lock()
        self._active_managers: dict[int, HlsManager] = {}
        self.ffmpeg_version = media_tool_version("ffmpeg")
        self.ffprobe_version = media_tool_version("ffprobe")

    def close(self) -> None:
        self.client.close()

    def mark_draining(self) -> None:
        try:
            self.request("POST", "/api/workers/register", json=self.registration_payload(draining=True))
        except Exception:  # noqa: BLE001
            # Shutdown must not hang just because the server is unavailable.
            pass

    def request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        response = self.client.request(method, path, **kwargs)
        if response.status_code == 409 and re.search(
            r"/conversions/\d+/(?:heartbeat|complete|fail|release)$", path
        ):
            raise LeaseLost(response.text)
        response.raise_for_status()
        if not response.content:
            return {}
        payload = response.json()
        if not isinstance(payload, dict):
            raise RuntimeError(f"Home TV returned an invalid response for {path}")
        return payload

    def claim(self) -> dict[str, Any] | None:
        payload = self.request(
            "POST",
            "/api/workers/conversions/claim",
            json=self.registration_payload(),
        )
        self.retry_after_seconds = max(1.0, float(payload.get("retry_after_seconds") or 5))
        job = payload.get("job")
        if isinstance(job, dict) and job.get("volume_id"):
            self.expected_volume_id = str(job["volume_id"])
        return job if isinstance(job, dict) else None

    def registration_payload(self, *, draining: bool = False) -> dict[str, Any]:
        return {
            "worker_id": self.worker_id,
            "display_name": self.worker_id,
            "protocol_version": WORKER_PROTOCOL_VERSION,
            "app_version": APP_VERSION,
            "path_prefixes": [server for server, _local in self.mappings],
            "concurrency": self.concurrency,
            "ffmpeg_threads": self.ffmpeg_threads,
            "video_encoder": self.video_encoder,
            "hardware_decode": self.hardware_decode,
            "ffmpeg_version": self.ffmpeg_version,
            "ffprobe_version": self.ffprobe_version,
            "draining": draining,
            "ssd_publication": bool(getattr(self, "staging_root", None)),
        }

    def _validate_publication_volume(self) -> None:
        if not self.publish_root.is_dir():
            raise RuntimeError(f"Publication root is not mounted: {self.publish_root}")
        actual = read_volume_identity(self.publish_root)
        if not actual:
            raise RuntimeError(f"Publication volume sentinel is missing from {self.publish_root}")
        if getattr(self, "expected_volume_id", None) and actual != self.expected_volume_id:
            raise RuntimeError("Publication volume identity does not match the HomeTV server")

    def preflight(self) -> dict[str, Any]:
        self.video_encoder = select_video_encoder(
            self.video_encoder_mode, gpu=self.nvenc_gpu,
            preset=self.nvenc_preset, cq=self.nvenc_cq,
        )
        self.hardware_decode = select_hardware_decode(
            self.hardware_decode, self.video_encoder, gpu=self.nvenc_gpu,
        )
        info = self.request("GET", "/api/workers/info")
        protocol = str(info.get("protocol_version") or "")
        if protocol != WORKER_PROTOCOL_VERSION:
            raise RuntimeError(
                f"Worker protocol {WORKER_PROTOCOL_VERSION} is incompatible with server protocol "
                f"{protocol or 'unknown'}"
            )
        self.expected_volume_id = str(info.get("volume_id") or "") or None
        missing = [f"{server}={local}" for server, local in self.mappings if not local.is_dir()]
        if missing:
            raise RuntimeError("Mapped source roots are unavailable: " + ", ".join(missing))
        self._validate_publication_volume()
        if self.staging_root:
            expected = info.get("publication_volume_id")
            if not expected or read_volume_identity(self.staging_root) != expected:
                raise RuntimeError("SSD publication volume identity differs from server")
            self.expected_staging_volume_id = expected
        self.scratch_root.mkdir(parents=True, exist_ok=True)
        free = shutil.disk_usage(self.scratch_root).free
        if free < self.min_free_bytes:
            raise RuntimeError(
                f"Scratch volume has {free / 1024**3:.1f} GiB free; "
                f"at least {self.min_free_bytes / 1024**3:.1f} GiB is required"
            )
        self.request("POST", "/api/workers/register", json=self.registration_payload())
        return {
            **info,
            "worker_id": self.worker_id,
            "scratch_free_bytes": free,
            "video_encoder": self.video_encoder,
            "hardware_decode": self.hardware_decode,
            "path_prefixes": [server for server, _local in self.mappings],
        }

    def release(self, job: dict[str, Any], reason: str) -> None:
        self.request(
            "POST",
            f"/api/workers/conversions/{int(job['media_id'])}/release",
            json={
                "worker_id": self.worker_id,
                "lease_token": job["lease_token"],
                "reason": reason[:1000] or "Worker is draining",
            },
        )

    def force_stop(self) -> None:
        self.force.set()
        with self._active_lock:
            managers = list(self._active_managers.items())
        for media_id, manager in managers:
            manager.request_cancel(media_id)

    def heartbeat(self, job: dict[str, Any], progress: dict[str, Any]) -> dict[str, Any]:
        return self.request(
            "POST",
            f"/api/workers/conversions/{int(job['media_id'])}/heartbeat",
            json={
                "worker_id": self.worker_id,
                "lease_token": job["lease_token"],
                **progress,
            },
        )

    def fail(self, job: dict[str, Any], error: str, *, retryable: bool = True) -> None:
        self.request(
            "POST",
            f"/api/workers/conversions/{int(job['media_id'])}/fail",
            json={
                "worker_id": self.worker_id,
                "lease_token": job["lease_token"],
                "error": error[-4000:] or "Remote conversion failed",
                "retryable": retryable,
            },
        )

    def _upload(self, package_root: Path, staging_id: str, *, destination_root: Path | None = None) -> Path:
        if not REMOTE_STAGING_ID.fullmatch(staging_id):
            raise ValueError("Remote staging identifier must be 40 lowercase hexadecimal characters")
        _validate_package_root(package_root)
        if destination_root is not None:
            actual = read_volume_identity(destination_root)
            if not actual or actual != getattr(self, "expected_staging_volume_id", None):
                raise RuntimeError("SSD publication mount identity changed")
        if destination_root is None and hasattr(self, "expected_volume_id"):
            self._validate_publication_volume()
        remote_root = (destination_root or self.publish_root) / ".remote-processing"
        remote_root.mkdir(parents=True, exist_ok=True)
        destination = remote_root / staging_id
        temporary = remote_root / f".copying-{staging_id}-{uuid.uuid4().hex}"
        if destination.exists():
            shutil.rmtree(destination)
        try:
            # File timestamps, flags, and extended attributes are not part of
            # the package contract.  Descriptor-relative traversal avoids both
            # replaying that metadata over SMB and following a path swapped to
            # a link or special file while the copy is in progress.
            _copy_package_tree(package_root, temporary)
            os.replace(temporary, destination)
        except Exception:
            shutil.rmtree(temporary, ignore_errors=True)
            raise
        return destination

    def process(self, job: dict[str, Any]) -> None:
        media_id = int(job["media_id"])
        server_source = str(job["source_path"])
        source_identity = (
            job.get("source_identity") if isinstance(job.get("source_identity"), dict) else None
        )
        source = resolve_mapped_file(server_source, self.mappings, source_identity)

        local_subtitles: list[dict[str, Any]] = []
        sidecar_paths: dict[str, str] = {}
        sidecar_identity: list[dict[str, Any]] = []
        for item in job.get("subtitle_sources") or []:
            if not isinstance(item, dict):
                continue
            server_path = str(item.get("path") or "")
            identity = item.get("identity") if isinstance(item.get("identity"), dict) else None
            local_path = resolve_mapped_file(server_path, self.mappings, identity)
            local_item = {key: value for key, value in item.items() if key != "identity"}
            local_item["path"] = str(local_path)
            if not local_item.get("format") and not local_path.suffix:
                local_item["format"] = Path(server_path).suffix.lower().lstrip(".")
            local_subtitles.append(local_item)
            sidecar_paths[str(local_path.resolve())] = server_path
            sidecar_identity.append(identity or {"path": server_path})

        self.scratch_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=f"home-tv-{media_id}-", dir=self.scratch_root) as scratch_name:
            scratch = Path(scratch_name)
            hls_config = job.get("hls") if isinstance(job.get("hls"), dict) else {}
            worker_settings = Settings(
                data_dir=scratch,
                transcode_root=None,
                generate_art=bool(hls_config.get("generate_art", True)),
                playback_ffmpeg_threads=max(1, int(getattr(self, "ffmpeg_threads", 0) or hls_config.get("ffmpeg_threads") or 4)),
                hls_x264_preset=str(hls_config.get("x264_preset") or "veryfast"),
                hls_x264_crf=int(hls_config.get("x264_crf") or 20),
                hls_video_encoder=getattr(self, "video_encoder", "libx264"),
                hls_nvenc_preset=getattr(self, "nvenc_preset", "p4"),
                hls_nvenc_cq=getattr(self, "nvenc_cq", 20),
                hls_nvenc_gpu=getattr(self, "nvenc_gpu", 0),
                hls_hardware_decode=getattr(self, "hardware_decode", "cpu"),
            )
            manager = HlsManager(worker_settings)
            with self._active_lock:
                self._active_managers[media_id] = manager
            progress_lock = threading.Lock()
            progress: dict[str, Any] = {
                "stage": "probing",
                "detail": "Remote worker is probing media.",
                "percent": 0.0,
            }
            lease_lost = threading.Event()
            heartbeat_stop = threading.Event()

            def heartbeat_loop() -> None:
                interval = max(5, int(job.get("heartbeat_seconds") or 20))
                while not heartbeat_stop.wait(interval):
                    with progress_lock:
                        current = dict(progress)
                    try:
                        response = self.heartbeat(job, current)
                        if response.get("cancel_requested"):
                            lease_lost.set()
                            manager.request_cancel(media_id)
                            return
                    except LeaseLost:
                        lease_lost.set()
                        manager.request_cancel(media_id)
                        return
                    except httpx.HTTPError:
                        # A temporary server/network outage is tolerated until the lease expires.
                        continue

            heartbeat_thread = threading.Thread(
                target=heartbeat_loop,
                name=f"home-tv-heartbeat-{media_id}",
                daemon=True,
            )
            heartbeat_thread.start()
            try:
                probe = (
                    job.get("probe")
                    if isinstance(job.get("probe"), dict)
                    else manager.probe_source(source, media_id=media_id)
                )
                local_plan = manager.build_plan(source, probe, subtitle_sources=local_subtitles)
                canonical_plan = canonicalize_plan(
                    local_plan,
                    server_source=server_source,
                    sidecar_paths=sidecar_paths,
                )
                canonical_probe = canonicalize_probe(probe, server_source)
                version_context = {
                    "source_path": server_source,
                    "source_identity": job.get("source_identity") or {},
                    "sidecar_identity": sidecar_identity,
                    "plan": canonical_plan,
                }

                def report(
                    stage: str,
                    current: int,
                    total: int,
                    seconds: float | None = None,
                    expected_duration: float | None = None,
                ) -> None:
                    stage_fraction = (
                        max(0.0, min(1.0, seconds / expected_duration))
                        if seconds is not None and expected_duration is not None and expected_duration > 0
                        else None
                    )
                    percent = (
                        100.0
                        if total <= 0
                        else (current + (stage_fraction or 0.0)) / total * 100.0
                    )
                    detail = f"Remote worker: {stage} {current}/{total}"
                    if stage_fraction is not None:
                        detail = f"Remote worker: {stage} {current + 1}/{total} · {stage_fraction * 100.0:.0f}%"
                    with progress_lock:
                        progress.update(
                            {
                                "stage": stage,
                                "detail": detail,
                                "current": current,
                                "total": total,
                                "percent": percent,
                            }
                        )

                result = manager.package(
                    media_id,
                    source,
                    probe=probe,
                    plan=local_plan,
                    subtitle_sources=local_subtitles,
                    progress=report,
                    version_context=version_context,
                )
                if lease_lost.is_set():
                    raise LeaseLost("Conversion lease was lost while packaging")
                version = str(result["version"])
                package_root = manager.version_dir(media_id, version)
                with progress_lock:
                    progress.update(
                        {"stage": "uploading", "detail": "Uploading the complete HLS package.", "percent": 98.0}
                    )
                self.heartbeat(job, dict(progress))
                use_ssd = job.get("publication_mode") == "ssd"
                if use_ssd and not self.staging_root:
                    raise RuntimeError("Server requested SSD handoff without a staging mount")
                if use_ssd:
                    self._upload(package_root, str(job["staging_id"]), destination_root=self.staging_root)
                else:
                    self._upload(package_root, str(job["staging_id"]))
                if lease_lost.is_set():
                    raise LeaseLost("Conversion lease was lost while uploading")
                self.request(
                    "POST",
                    f"/api/workers/conversions/{media_id}/{'stage' if use_ssd else 'complete'}",
                    json={
                        "worker_id": self.worker_id,
                        "lease_token": job["lease_token"],
                        "staging_id": job["staging_id"],
                        "version": version,
                        "probe": canonical_probe,
                        "plan": canonical_plan,
                    },
                )
                print(f"{'staged' if use_ssd else 'published'} {media_id} {version} {job.get('title') or ''}", flush=True)
            finally:
                heartbeat_stop.set()
                heartbeat_thread.join(timeout=5)
                with self._active_lock:
                    self._active_managers.pop(media_id, None)

    def run_slot(self, *, once: bool, poll_seconds: float) -> int:
        completed = 0
        while not self.stop.is_set():
            try:
                job = self.claim()
            except httpx.HTTPError as exc:
                print(f"claim failed: {exc}", file=sys.stderr, flush=True)
                if once:
                    return completed
                self.stop.wait(max(poll_seconds, self.retry_after_seconds))
                continue
            if not job:
                if once:
                    return completed
                self.stop.wait(max(poll_seconds, self.retry_after_seconds))
                continue
            try:
                self.process(job)
                completed += 1
            except LeaseLost as exc:
                print(f"lease lost for {job.get('media_id')}: {exc}", file=sys.stderr, flush=True)
            except Exception as exc:  # noqa: BLE001
                print(f"conversion failed for {job.get('media_id')}: {exc}", file=sys.stderr, flush=True)
                try:
                    if self.force.is_set():
                        self.release(job, "Worker stopped before conversion completed")
                    else:
                        self.fail(job, str(exc), retryable=True)
                except (LeaseLost, httpx.HTTPError) as report_error:
                    print(f"failure report was not accepted: {report_error}", file=sys.stderr, flush=True)
            if once:
                return completed
        return completed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run this computer as a leased Home TV HLS conversion worker")
    parser.add_argument("--server", default=os.getenv("HOME_TV_SERVER_URL", "https://hometv.home"))
    parser.add_argument("--token", default=os.getenv("HOME_TV_WORKER_TOKEN", ""))
    parser.add_argument(
        "--token-file",
        type=Path,
        default=Path(os.environ["HOME_TV_WORKER_TOKEN_FILE"]) if os.getenv("HOME_TV_WORKER_TOKEN_FILE") else None,
    )
    parser.add_argument(
        "--worker-id",
        default=os.getenv("HOME_TV_WORKER_ID") or None,
    )
    parser.add_argument(
        "--worker-id-file",
        type=Path,
        default=Path(os.getenv("HOME_TV_WORKER_ID_FILE", "~/.config/home-tv/worker-id")),
    )
    parser.add_argument("--map", dest="mappings", action="append", type=parse_path_mapping, default=[])
    parser.add_argument(
        "--publish-root",
        type=Path,
        default=Path(os.getenv("HOME_TV_WORKER_PUBLISH_ROOT", "/Volumes/bulk1/home-tv/transcodes")),
    )
    parser.add_argument(
        "--scratch-root",
        type=Path,
        default=Path(os.getenv("HOME_TV_WORKER_SCRATCH_ROOT", tempfile.gettempdir())) / "home-tv-worker",
    )
    parser.add_argument("--concurrency", type=int, default=int(os.getenv("HOME_TV_WORKER_CONCURRENCY", "2")))
    parser.add_argument("--staging-root", type=Path,
                        default=Path(os.environ["HOME_TV_WORKER_STAGING_ROOT"]) if os.getenv("HOME_TV_WORKER_STAGING_ROOT") else None)
    parser.add_argument("--video-encoder", choices=("cpu", "nvenc", "auto"),
                        default=os.getenv("HOME_TV_WORKER_VIDEO_ENCODER", "cpu"))
    parser.add_argument("--hardware-decode", choices=("cpu", "cuda", "auto"),
                        default=os.getenv("HOME_TV_WORKER_HARDWARE_DECODE", "cpu"))
    parser.add_argument("--nvenc-preset", choices=tuple(f"p{i}" for i in range(1, 8)),
                        default=os.getenv("HOME_TV_WORKER_NVENC_PRESET", "p4"))
    parser.add_argument("--nvenc-cq", type=int, choices=range(1, 52),
                        default=int(os.getenv("HOME_TV_WORKER_NVENC_CQ", "20")))
    parser.add_argument("--nvenc-gpu", type=int,
                        default=int(os.getenv("HOME_TV_WORKER_NVENC_GPU", "0")))
    parser.add_argument(
        "--ffmpeg-threads",
        type=int,
        default=int(os.getenv("HOME_TV_WORKER_FFMPEG_THREADS", "4")),
    )
    parser.add_argument(
        "--min-free-gb",
        type=float,
        default=float(os.getenv("HOME_TV_WORKER_MIN_FREE_GB", "5")),
    )
    parser.add_argument("--poll-seconds", type=float, default=float(os.getenv("HOME_TV_WORKER_POLL_SECONDS", "5")))
    parser.add_argument("--drain-timeout", type=float, default=float(os.getenv("HOME_TV_WORKER_DRAIN_TIMEOUT", "300")))
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--doctor", action="store_true", help="Validate connectivity, credentials, mounts, and tools")
    parser.add_argument(
        "--ca-file",
        type=Path,
        default=Path(os.environ["HOME_TV_WORKER_CA_FILE"]) if os.getenv("HOME_TV_WORKER_CA_FILE") else None,
        help="Custom CA certificate for the HomeTV server",
    )
    parser.add_argument("--insecure", action="store_true", help="Disable TLS certificate verification")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    token = read_worker_token(args.token, args.token_file)
    if not token:
        print("A worker token is required via --token, --token-file, or HOME_TV_WORKER_TOKEN", file=sys.stderr)
        return 2
    missing_tools = [tool for tool in ("ffmpeg", "ffprobe") if shutil.which(tool) is None]
    if missing_tools:
        print(
            f"Required media tool{'s are' if len(missing_tools) != 1 else ' is'} not available on PATH: "
            + ", ".join(missing_tools),
            file=sys.stderr,
        )
        return 2
    mappings = args.mappings or environment_path_mappings() or default_path_mappings()
    worker_id = load_worker_id(args.worker_id, args.worker_id_file)
    concurrency = 1 if args.once else max(1, min(8, int(args.concurrency)))
    worker = RemoteConversionWorker(
        server_url=args.server,
        token=token,
        worker_id=worker_id,
        mappings=mappings,
        publish_root=args.publish_root,
        scratch_root=args.scratch_root,
        insecure=args.insecure,
        ca_file=args.ca_file,
        concurrency=concurrency,
        ffmpeg_threads=max(1, int(args.ffmpeg_threads)),
        min_free_gb=max(0.0, float(args.min_free_gb)),
        video_encoder=args.video_encoder,
        nvenc_preset=args.nvenc_preset,
        nvenc_cq=args.nvenc_cq,
        nvenc_gpu=args.nvenc_gpu,
        hardware_decode=args.hardware_decode,
        staging_root=args.staging_root,
    )
    # The client has copied the credential into its private Authorization
    # header. Do not let FFmpeg/FFprobe children inherit the worker token.
    os.environ.pop("HOME_TV_WORKER_TOKEN", None)
    try:
        preflight = worker.preflight() if hasattr(worker, "preflight") else {}
    except Exception as exc:  # noqa: BLE001
        print(f"Worker preflight failed: {exc}", file=sys.stderr)
        worker.close()
        return 2
    if args.doctor:
        print(json.dumps(preflight, indent=2, sort_keys=True))
        worker.close()
        return 0
    drain_handler, previous_signal_handlers = install_drain_signal_handlers(
        worker.stop,
        force=getattr(worker, "force", None),
        on_force=getattr(worker, "force_stop", None),
        drain_timeout=max(0.0, float(args.drain_timeout)),
    )
    try:
        with ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="home-tv-remote") as executor:
            futures = [
                executor.submit(worker.run_slot, once=args.once, poll_seconds=max(1.0, args.poll_seconds))
                for _ in range(concurrency)
            ]
            total = sum(future.result() for future in futures)
    finally:
        try:
            if drain_handler.received_signal is not None and hasattr(worker, "mark_draining"):
                worker.mark_draining()
            worker.close()
        finally:
            restore_signal_handlers(previous_signal_handlers)
    if drain_handler.received_signal is not None:
        return 128 + drain_handler.received_signal
    return 0 if total or not args.once else 3


if __name__ == "__main__":
    raise SystemExit(main())
