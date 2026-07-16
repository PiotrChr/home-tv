from __future__ import annotations

import argparse
import copy
import json
import os
import re
import shutil
import signal
import socket
import stat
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
from .transcode import HlsManager


class LeaseLost(RuntimeError):
    pass


SMB_MTIME_TOLERANCE_NS = 1_000
SMB_SHORT_NAME = re.compile(
    r"^[A-Z0-9_]{1,6}~[A-Z0-9](?:\.[A-Z0-9]{1,3})?$",
    re.IGNORECASE,
)
REMOTE_STAGING_ID = re.compile(r"[0-9a-f]{40}")


class DrainSignalHandler:
    def __init__(self, stop: threading.Event) -> None:
        self.stop = stop
        self.received_signal: int | None = None

    def __call__(self, signum: int, _frame: Any) -> None:
        if self.received_signal is None:
            self.received_signal = signum
        self.stop.set()


def install_drain_signal_handlers(
    stop: threading.Event,
) -> tuple[DrainSignalHandler, dict[signal.Signals, Any]]:
    handler = DrainSignalHandler(stop)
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
    ) -> None:
        self.server_url = server_url.rstrip("/")
        self.worker_id = worker_id
        self.mappings = mappings
        self.publish_root = publish_root.expanduser().resolve()
        self.scratch_root = scratch_root.expanduser().resolve()
        self.client = httpx.Client(
            base_url=self.server_url,
            headers={"Authorization": f"Bearer {token}"},
            verify=not insecure,
            timeout=httpx.Timeout(900.0, connect=15.0),
        )
        self.stop = threading.Event()

    def close(self) -> None:
        self.client.close()

    def request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        response = self.client.request(method, path, **kwargs)
        if response.status_code == 409:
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
            json={"worker_id": self.worker_id},
        )
        job = payload.get("job")
        return job if isinstance(job, dict) else None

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

    def _upload(self, package_root: Path, staging_id: str) -> Path:
        if not REMOTE_STAGING_ID.fullmatch(staging_id):
            raise ValueError("Remote staging identifier must be 40 lowercase hexadecimal characters")
        _validate_package_root(package_root)
        remote_root = self.publish_root / ".remote-processing"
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
                playback_ffmpeg_threads=max(1, int(hls_config.get("ffmpeg_threads") or 4)),
                hls_x264_preset=str(hls_config.get("x264_preset") or "veryfast"),
                hls_x264_crf=int(hls_config.get("x264_crf") or 20),
            )
            manager = HlsManager(worker_settings)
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

                def report(stage: str, current: int, total: int) -> None:
                    with progress_lock:
                        progress.update(
                            {
                                "stage": stage,
                                "detail": f"Remote worker: {stage} {current}/{total}",
                                "current": current,
                                "total": total,
                                "percent": 100.0 if total <= 0 else current / total * 100.0,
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
                self._upload(package_root, str(job["staging_id"]))
                if lease_lost.is_set():
                    raise LeaseLost("Conversion lease was lost while uploading")
                self.request(
                    "POST",
                    f"/api/workers/conversions/{media_id}/complete",
                    json={
                        "worker_id": self.worker_id,
                        "lease_token": job["lease_token"],
                        "staging_id": job["staging_id"],
                        "version": version,
                        "probe": canonical_probe,
                        "plan": canonical_plan,
                    },
                )
                print(f"published {media_id} {version} {job.get('title') or ''}", flush=True)
            finally:
                heartbeat_stop.set()
                heartbeat_thread.join(timeout=5)

    def run_slot(self, *, once: bool, poll_seconds: float) -> int:
        completed = 0
        while not self.stop.is_set():
            try:
                job = self.claim()
            except httpx.HTTPError as exc:
                print(f"claim failed: {exc}", file=sys.stderr, flush=True)
                if once:
                    return completed
                self.stop.wait(poll_seconds)
                continue
            if not job:
                if once:
                    return completed
                self.stop.wait(poll_seconds)
                continue
            try:
                self.process(job)
                completed += 1
            except LeaseLost as exc:
                print(f"lease lost for {job.get('media_id')}: {exc}", file=sys.stderr, flush=True)
            except Exception as exc:  # noqa: BLE001
                print(f"conversion failed for {job.get('media_id')}: {exc}", file=sys.stderr, flush=True)
                try:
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
        "--worker-id",
        default=os.getenv("HOME_TV_WORKER_ID", f"{socket.gethostname()}-{os.getpid()}"),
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
    parser.add_argument("--concurrency", type=int, default=2)
    parser.add_argument("--poll-seconds", type=float, default=5.0)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--insecure", action="store_true", help="Disable TLS certificate verification")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not args.token:
        print("A worker token is required via --token or HOME_TV_WORKER_TOKEN", file=sys.stderr)
        return 2
    missing_tools = [tool for tool in ("ffmpeg", "ffprobe") if shutil.which(tool) is None]
    if missing_tools:
        print(
            f"Required media tool{'s are' if len(missing_tools) != 1 else ' is'} not available on PATH: "
            + ", ".join(missing_tools),
            file=sys.stderr,
        )
        return 2
    mappings = args.mappings or default_path_mappings()
    worker = RemoteConversionWorker(
        server_url=args.server,
        token=args.token,
        worker_id=args.worker_id,
        mappings=mappings,
        publish_root=args.publish_root,
        scratch_root=args.scratch_root,
        insecure=args.insecure,
    )
    # The client has copied the credential into its private Authorization
    # header. Do not let FFmpeg/FFprobe children inherit the worker token.
    os.environ.pop("HOME_TV_WORKER_TOKEN", None)
    concurrency = 1 if args.once else max(1, min(8, int(args.concurrency)))
    drain_handler, previous_signal_handlers = install_drain_signal_handlers(worker.stop)
    try:
        with ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="home-tv-remote") as executor:
            futures = [
                executor.submit(worker.run_slot, once=args.once, poll_seconds=max(1.0, args.poll_seconds))
                for _ in range(concurrency)
            ]
            total = sum(future.result() for future in futures)
    finally:
        try:
            worker.close()
        finally:
            restore_signal_handlers(previous_signal_handlers)
    if drain_handler.received_signal is not None:
        return 128 + drain_handler.received_signal
    return 0 if total or not args.once else 3


if __name__ == "__main__":
    raise SystemExit(main())
