from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import shutil
import stat
import subprocess
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from charset_normalizer import from_bytes

from .config import Settings


HLS_SEGMENT_SECONDS = 4
HLS_VERSION = 7
HLS_PACKAGE_FORMAT_VERSION = 3
HLS_READINESS_CACHE_MAX_ENTRIES = 512
HLS_VIDEO_CODEC = "h264"
HLS_AUDIO_CODEC = "aac"
HLS_SAFE_VIDEO_PIXEL_FORMATS = {"yuv420p", "yuvj420p"}
HLS_TEXT_SUBTITLE_CODECS = {"ass", "mov_text", "ssa", "subrip", "text", "webvtt"}
HLS_IMAGE_SUBTITLE_CODECS = {"dvb_subtitle", "dvd_subtitle", "hdmv_pgs_subtitle", "pgssub", "xsub"}
HLS_SIDECAR_SUBTITLE_DEMUXERS = {
    "ass": "ass",
    "srt": "srt",
    "ssa": "ass",
    "webvtt": "webvtt",
}
MOJIBAKE_UTF8_BOM_SIGNATURE = "ď»ż".encode("utf-8")
SRT_FALLBACK_ENCODINGS = ("cp1250", "cp1251", "cp1252", "iso8859_1", "iso8859_2", "koi8_r")
FFPROBE_TIMEOUT_SECONDS = 60
FFPROBE_TIMEOUT_ATTEMPTS = 2
ProgressCallback = Callable[[str, int, int, float | None, float | None], None]
FfmpegProgressCallback = Callable[[float], None]
ReadinessFingerprint = tuple[tuple[Path, tuple[int, ...]], ...]


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _integer(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _tags(stream: dict[str, Any]) -> dict[str, Any]:
    value = stream.get("tags")
    return value if isinstance(value, dict) else {}


def _disposition(stream: dict[str, Any]) -> dict[str, Any]:
    value = stream.get("disposition")
    return value if isinstance(value, dict) else {}


def _is_attached_picture(stream: dict[str, Any]) -> bool:
    return (_integer(_disposition(stream).get("attached_pic")) or 0) == 1


def _stream_language(stream: dict[str, Any]) -> str:
    tags = _tags(stream)
    return str(tags.get("language") or tags.get("LANGUAGE") or "und").strip().lower() or "und"


def _stream_title(stream: dict[str, Any]) -> str | None:
    tags = _tags(stream)
    value = str(tags.get("title") or tags.get("TITLE") or "").strip()
    return value or None


def _quote_attribute(value: Any) -> str:
    return str(value or "").replace("\\", "\\\\").replace('"', '\\"').replace("\r", " ").replace("\n", " ")


def _safe_component(value: Any, fallback: str) -> str:
    text = re.sub(r"[^a-z0-9]+", "-", str(value or "").strip().lower()).strip("-")
    return text[:48] or fallback


def _frame_rate(stream: dict[str, Any]) -> float | None:
    value = str(stream.get("avg_frame_rate") or stream.get("r_frame_rate") or "").strip()
    if not value:
        return None
    numerator, separator, denominator = value.partition("/")
    try:
        result = float(numerator) / float(denominator) if separator else float(numerator)
    except (TypeError, ValueError, ZeroDivisionError):
        return None
    return result if math.isfinite(result) and result > 0 else None


def _stream_bitrate(stream: dict[str, Any]) -> int | None:
    bitrate = _integer(stream.get("bit_rate"))
    if bitrate and bitrate > 0:
        return bitrate
    tags = _tags(stream)
    bitrate = _integer(tags.get("BPS") or tags.get("BPS-eng"))
    return bitrate if bitrate and bitrate > 0 else None


def _video_is_baseline_compatible(stream: dict[str, Any] | None) -> tuple[bool, list[str]]:
    if not stream:
        return False, ["source has no video stream"]
    reasons: list[str] = []
    codec = str(stream.get("codec_name") or "").lower()
    pixel_format = str(stream.get("pix_fmt") or "").lower()
    profile = str(stream.get("profile") or "").lower()
    field_order = str(stream.get("field_order") or "").lower()
    bits = _integer(stream.get("bits_per_raw_sample") or stream.get("bits_per_sample"))
    level = _integer(stream.get("level"))
    if codec != HLS_VIDEO_CODEC:
        reasons.append(f"{codec or 'unknown'} video requires the H.264 compatibility rendition")
    if pixel_format not in HLS_SAFE_VIDEO_PIXEL_FORMATS:
        reasons.append(f"{pixel_format or 'unknown'} pixel format is not baseline yuv420p")
    if bits and bits > 8:
        reasons.append(f"{bits}-bit video is not baseline 8-bit H.264")
    if "10" in profile or "4:2:2" in profile or "4:4:4" in profile:
        reasons.append(f"{stream.get('profile')} profile is not broadly compatible")
    if codec == HLS_VIDEO_CODEC and level and level > 52:
        reasons.append(f"H.264 level {level / 10:.1f} exceeds the compatibility ceiling")
    if field_order not in {"", "progressive", "unknown"}:
        reasons.append(f"{field_order} video is interlaced")
    return not reasons, reasons


def _audio_can_copy(stream: dict[str, Any]) -> tuple[bool, str | None]:
    codec = str(stream.get("codec_name") or "").lower()
    profile = str(stream.get("profile") or "").lower()
    channels = _integer(stream.get("channels")) or 0
    channel_layout = str(stream.get("channel_layout") or "").lower()
    sample_rate = _integer(stream.get("sample_rate")) or 0
    if codec != HLS_AUDIO_CODEC:
        return False, f"{codec or 'unknown'} audio requires AAC"
    if profile and profile not in {"lc", "aac lc", "low complexity"}:
        return False, f"AAC profile {stream.get('profile')} is not AAC-LC"
    if channels > 6:
        return False, f"{channels}-channel AAC requires a browser-safe 5.1 rendition"
    if channels == 6 and channel_layout != "5.1":
        return False, f"AAC {channel_layout or 'unknown'} channel layout requires browser-safe 5.1 normalization"
    if sample_rate and sample_rate not in {32000, 44100, 48000}:
        return False, f"{sample_rate} Hz AAC requires normalization"
    return True, None


def _subtitle_kind(codec: str) -> str:
    if codec in HLS_TEXT_SUBTITLE_CODECS:
        return "text"
    if codec in HLS_IMAGE_SUBTITLE_CODECS:
        return "image"
    return "unsupported"


class HlsManager:
    """Builds immutable, versioned HLS VOD packages and atomically publishes them."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self.processes: dict[tuple[int, int, int, str], subprocess.Popen[Any]] = {}
        self._process_lock = threading.Lock()
        self._media_locks: dict[int, threading.RLock] = {}
        self._media_locks_lock = threading.Lock()
        self._ready_packages: OrderedDict[Path, ReadinessFingerprint] = OrderedDict()
        self._readiness_cache_lock = threading.Lock()
        self._cancelled_media: set[int] = set()
        self._cancelled_media_lock = threading.Lock()

    def process_key(
        self,
        media_id: int,
        audio_track: int = 0,
        start_seconds: int = 0,
        vod: bool = True,
    ) -> tuple[int, int, int, str]:
        return (
            int(media_id),
            max(0, int(audio_track or 0)),
            max(0, int(start_seconds or 0)),
            "vod" if vod else "event",
        )

    def _media_lock(self, media_id: int) -> threading.RLock:
        with self._media_locks_lock:
            return self._media_locks.setdefault(int(media_id), threading.RLock())

    def _stop_process(self, key: tuple[int, int, int, str], timeout: float = 2.0) -> None:
        with self._process_lock:
            process = self.processes.pop(key, None)
        if not process or process.poll() is not None:
            return
        process.terminate()
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=timeout)

    def request_cancel(self, media_id: int) -> None:
        selected = int(media_id)
        with self._cancelled_media_lock:
            self._cancelled_media.add(selected)
        with self._process_lock:
            keys = [key for key in self.processes if key[0] == selected]
        for key in keys:
            self._stop_process(key)

    def clear_cancel(self, media_id: int) -> None:
        with self._cancelled_media_lock:
            self._cancelled_media.discard(int(media_id))

    def cancellation_requested(self, media_id: int) -> bool:
        with self._cancelled_media_lock:
            return int(media_id) in self._cancelled_media

    def _raise_if_cancelled(self, media_id: int) -> None:
        if self.cancellation_requested(media_id):
            raise RuntimeError("HLS packaging yielded to an on-demand playback request")

    def media_root(self, media_id: int) -> Path:
        return self.settings.transcode_dir / str(int(media_id))

    def version_dir(self, media_id: int, version: str) -> Path:
        return self.media_root(media_id) / str(version)

    def current_pointer_path(self, media_id: int) -> Path:
        return self.media_root(media_id) / "current.json"

    def current_version(self, media_id: int) -> str | None:
        pointer = self.current_pointer_path(media_id)
        try:
            payload = json.loads(pointer.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        version = str(payload.get("version") or "").strip()
        if not re.fullmatch(r"v[0-9a-f]{16}", version):
            return None
        return version

    def published_root(self, media_id: int, version: str | None = None) -> Path | None:
        selected = version or self.current_version(media_id)
        if not selected:
            return None
        root = self.version_dir(media_id, selected)
        return root if root.is_dir() else None

    def master_path(self, media_id: int, version: str | None = None) -> Path | None:
        root = self.published_root(media_id, version)
        return root / "master.m3u8" if root else None

    def thumbnail_path(self, media_id: int) -> Path | None:
        root = self.published_root(media_id)
        thumbnail = root / "thumbnail.jpg" if root else None
        return thumbnail if thumbnail and thumbnail.is_file() else None

    def package_ready(self, media_id: int, version: str | None = None) -> bool:
        # Serialize misses for a title, while allowing unrelated titles to validate
        # concurrently. Packaging also holds this reentrant title lock.
        with self._media_lock(media_id):
            root = self.published_root(media_id, version)
            if not root:
                return False
            with self._readiness_cache_lock:
                cached = self._ready_packages.get(root)
            try:
                if cached and self._readiness_fingerprint(path for path, _ in cached) == cached:
                    with self._readiness_cache_lock:
                        if root in self._ready_packages:
                            self._ready_packages.move_to_end(root)
                    return True
                self.invalidate_readiness(media_id, version)
                metadata = json.loads((root / "package.json").read_text(encoding="utf-8"))
                if not isinstance(metadata, dict):
                    return False
                package_format_version = _integer(metadata.get("package_format_version"))
                if package_format_version and package_format_version > HLS_PACKAGE_FORMAT_VERSION:
                    return False
                before = self._readiness_fingerprint(self._readiness_control_files(root))
                self.validate_package(root, probe_streams=False)
                after = self._readiness_fingerprint(path for path, _ in before)
                if before != after:
                    return False
                self._cache_readiness(root, after)
                return True
            except (OSError, ValueError, RuntimeError):
                self.invalidate_readiness(media_id, version)
                return False

    @staticmethod
    def _readiness_fingerprint(paths: Iterable[Path]) -> ReadinessFingerprint:
        result = []
        for path in paths:
            info = path.stat()
            if not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
                raise RuntimeError("HLS control file is missing or empty")
            result.append((path, (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)))
        return tuple(result)

    def _readiness_control_files(self, root: Path) -> list[Path]:
        # Only manifests and init segments need checking on cache hits. Media
        # segments are immutable after publication; a failed asset read evicts
        # the receipt so the next start checks the complete package again.
        resolved_root = root.resolve()
        lexical_root = root.absolute()
        controls = {lexical_root / "package.json"}
        pending = [lexical_root / "master.m3u8"]
        visited: set[Path] = set()
        while pending:
            playlist = pending.pop()
            if playlist in controls:
                continue
            controls.add(playlist)
            resolved_playlist = playlist.resolve()
            if not resolved_playlist.is_relative_to(resolved_root):
                raise RuntimeError("HLS playlist escapes its package root")
            if resolved_playlist in visited:
                continue
            visited.add(resolved_playlist)
            for reference in self._playlist_references(playlist):
                target = playlist.parent / reference
                if target.suffix not in {".m3u8", ".mp4"}:
                    continue
                target = Path(os.path.normpath(target))
                if not target.resolve().is_relative_to(resolved_root):
                    raise RuntimeError("HLS playlist escapes its package root")
                if target.suffix == ".m3u8":
                    pending.append(target)
                elif target.suffix == ".mp4":
                    controls.add(target)
        return sorted(controls)

    def _cache_readiness(self, root: Path, fingerprint: ReadinessFingerprint) -> None:
        with self._readiness_cache_lock:
            self._ready_packages[root] = fingerprint
            self._ready_packages.move_to_end(root)
            while len(self._ready_packages) > HLS_READINESS_CACHE_MAX_ENTRIES:
                self._ready_packages.popitem(last=False)

    def _remember_published_package(self, media_id: int, version: str) -> None:
        root = self.version_dir(media_id, version)
        try:
            self._cache_readiness(root, self._readiness_fingerprint(self._readiness_control_files(root)))
        except (OSError, RuntimeError):
            self.invalidate_readiness(media_id, version)

    def invalidate_readiness(self, media_id: int, version: str | None = None) -> None:
        with self._readiness_cache_lock:
            if version:
                self._ready_packages.pop(self.version_dir(media_id, version), None)
            else:
                media_root = self.media_root(media_id)
                for root in list(self._ready_packages):
                    if root.parent == media_root:
                        self._ready_packages.pop(root, None)

    def asset_path(self, media_id: int, version: str, filename: str) -> Path:
        if not re.fullmatch(r"v[0-9a-f]{16}", version):
            raise ValueError("Invalid HLS version")
        root = self.version_dir(media_id, version).resolve()
        target = (root / filename).resolve()
        try:
            target.relative_to(root)
        except ValueError as exc:
            raise ValueError("Invalid HLS asset path") from exc
        return target

    def _prepare_download_input(self, source: Path) -> None:
        """Recover zero-mode files on opted-in Downloads shares, without widening access."""
        if not getattr(self.settings, "repair_download_permissions", False):
            return
        downloads = Path(self.settings.downloads_dir).resolve()
        try:
            metadata = source.lstat()
            resolved = source.resolve(strict=True)
        except OSError:
            return  # Let FFprobe/FFmpeg report missing or inaccessible paths.
        if (
            not resolved.is_relative_to(downloads)
            or not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.geteuid()
            or stat.S_IMODE(metadata.st_mode) != 0
        ):
            return
        try:
            # Never add group/world access, execute bits, or change ownership.
            # Refuse a leaf symlink if the file was replaced since lstat.
            os.chmod(resolved, stat.S_IRUSR, follow_symlinks=False)
            with resolved.open("rb") as stream:
                stream.read(1)
        except OSError as exc:
            raise RuntimeError(
                f"Cannot restore owner-read permission for Downloads file {source}: {exc}. "
                "Check the storage share's permissions and mount settings."
            ) from exc
        logging.getLogger(__name__).warning("Restored owner-read permission for Downloads file %s", source)

    def probe_source(self, source: Path, *, media_id: int | None = None) -> dict[str, Any]:
        self._prepare_download_input(source)
        command = [
            "ffprobe",
            "-v",
            "error",
            "-show_format",
            "-show_streams",
            "-show_chapters",
            "-of",
            "json",
            str(source),
        ]
        result: subprocess.CompletedProcess[str] | None = None
        for attempt in range(FFPROBE_TIMEOUT_ATTEMPTS):
            if media_id is not None:
                self._raise_if_cancelled(media_id)
            try:
                result = subprocess.run(
                    command,
                    check=False,
                    text=True,
                    capture_output=True,
                    timeout=FFPROBE_TIMEOUT_SECONDS,
                )
                if media_id is not None:
                    self._raise_if_cancelled(media_id)
                break
            except subprocess.TimeoutExpired as exc:
                if media_id is not None:
                    self._raise_if_cancelled(media_id)
                if attempt + 1 >= FFPROBE_TIMEOUT_ATTEMPTS:
                    raise RuntimeError(
                        f"ffprobe timed out for {source} after {FFPROBE_TIMEOUT_ATTEMPTS} attempts"
                    ) from exc
                # A busy SMB mount can temporarily stall file opens even when
                # the source is healthy. Let the mount recover before retrying
                # inside the same leased job instead of consuming a job retry.
                time.sleep(2)
                if media_id is not None:
                    self._raise_if_cancelled(media_id)
            except OSError as exc:
                raise RuntimeError(f"ffprobe failed for {source}: {exc}") from exc
        if result is None:
            raise RuntimeError(f"ffprobe failed for {source}")
        if result.returncode != 0:
            detail = (result.stderr or "ffprobe returned a non-zero exit code").strip()
            raise RuntimeError(f"ffprobe failed for {source}: {detail[-1000:]}")
        try:
            payload = json.loads(result.stdout or "{}")
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"ffprobe returned invalid JSON for {source}") from exc
        if not isinstance(payload, dict):
            raise RuntimeError(f"ffprobe returned an invalid payload for {source}")
        return payload

    def keyframes_are_segmentable(
        self,
        source: Path,
        duration_seconds: float | None,
        segment_seconds: int = HLS_SEGMENT_SECONDS,
    ) -> tuple[bool, dict[str, Any]]:
        self._prepare_download_input(source)
        duration = max(0.0, float(duration_seconds or 0))
        sample_length = min(60.0, duration) if duration else 60.0
        starts = [0.0]
        if duration > 180:
            starts.extend([max(0.0, duration / 2 - sample_length / 2), max(0.0, duration - sample_length)])
        elif duration > 75:
            starts.append(max(0.0, duration - sample_length))
        starts = list(dict.fromkeys(round(value, 3) for value in starts))
        max_allowed_gap = float(segment_seconds) * 1.5
        sample_results: list[dict[str, Any]] = []
        for start in starts:
            interval = f"{start}%+{sample_length}" if start > 0 else f"%+{sample_length}"
            command = [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-skip_frame",
                "nokey",
                "-read_intervals",
                interval,
                "-show_entries",
                "frame=best_effort_timestamp_time,pkt_dts_time",
                "-of",
                "json",
                str(source),
            ]
            try:
                result = subprocess.run(command, check=False, text=True, capture_output=True, timeout=90)
                payload = json.loads(result.stdout or "{}") if result.returncode == 0 else {}
            except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
                payload = {}
            timestamps: list[float] = []
            for frame in payload.get("frames", []) if isinstance(payload, dict) else []:
                if not isinstance(frame, dict):
                    continue
                value = _number(frame.get("best_effort_timestamp_time") or frame.get("pkt_dts_time"))
                if value is not None:
                    timestamps.append(value)
            timestamps = sorted(set(timestamps))
            gaps = [later - earlier for earlier, later in zip(timestamps, timestamps[1:]) if later > earlier]
            max_gap = max(gaps, default=0.0)
            sample_duration = min(sample_length, max(0.0, duration - start)) if duration else sample_length
            enough_evidence = len(timestamps) >= 2 or (sample_duration <= max_allowed_gap and bool(timestamps))
            safe = enough_evidence and max_gap <= max_allowed_gap + 0.05
            sample_results.append(
                {
                    "start_seconds": start,
                    "duration_seconds": sample_duration,
                    "keyframes": len(timestamps),
                    "max_gap_seconds": round(max_gap, 3),
                    "safe": safe,
                }
            )
        return bool(sample_results and all(sample["safe"] for sample in sample_results)), {
            "sampled": sample_results,
            "maximum_allowed_gap_seconds": max_allowed_gap,
        }

    def build_plan(
        self,
        source: Path,
        probe: dict[str, Any] | None = None,
        *,
        inspect_keyframes: bool = True,
        subtitle_sources: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        payload = probe or self.probe_source(source)
        streams = [stream for stream in payload.get("streams", []) if isinstance(stream, dict)]
        video_streams = [
            stream
            for stream in streams
            if stream.get("codec_type") == "video" and not _is_attached_picture(stream)
        ]
        audio_streams = [stream for stream in streams if stream.get("codec_type") == "audio"]
        subtitle_streams = [stream for stream in streams if stream.get("codec_type") == "subtitle"]
        format_data = payload.get("format") if isinstance(payload.get("format"), dict) else {}
        duration = _number(format_data.get("duration"))
        warnings: list[str] = []
        video_plan: dict[str, Any] | None = None
        if video_streams:
            stream = video_streams[0]
            compatible, reasons = _video_is_baseline_compatible(stream)
            keyframes_safe = False
            keyframe_probe: dict[str, Any] = {"sampled": [], "maximum_allowed_gap_seconds": HLS_SEGMENT_SECONDS * 1.5}
            if compatible and inspect_keyframes:
                keyframes_safe, keyframe_probe = self.keyframes_are_segmentable(source, duration)
                if not keyframes_safe:
                    reasons.append("source keyframes are not frequent enough for independent four-second segments")
            elif compatible:
                keyframes_safe = True
            action = "copy" if compatible and keyframes_safe else "transcode"
            video_plan = {
                "source_index": _integer(stream.get("index")) or 0,
                "codec": str(stream.get("codec_name") or "unknown"),
                "profile": stream.get("profile"),
                "level": stream.get("level"),
                "pixel_format": stream.get("pix_fmt"),
                "width": _integer(stream.get("width")),
                "height": _integer(stream.get("height")),
                "frame_rate": _frame_rate(stream),
                "bitrate": _stream_bitrate(stream),
                "field_order": stream.get("field_order"),
                "color_primaries": stream.get("color_primaries"),
                "color_transfer": stream.get("color_transfer"),
                "color_space": stream.get("color_space"),
                "action": action,
                "output_codec": HLS_VIDEO_CODEC,
                "reasons": reasons,
                "keyframes": keyframe_probe,
            }

        audio_plan: list[dict[str, Any]] = []
        default_audio_seen = False
        for relative_index, stream in enumerate(audio_streams):
            disposition = _disposition(stream)
            can_copy, reason = _audio_can_copy(stream)
            channels = _integer(stream.get("channels"))
            output_channels = min(channels, 6) if channels else channels
            default = bool(disposition.get("default")) and not default_audio_seen
            if default:
                default_audio_seen = True
            audio_plan.append(
                {
                    "index": relative_index,
                    "source_index": _integer(stream.get("index")),
                    "codec": str(stream.get("codec_name") or "unknown"),
                    "profile": stream.get("profile"),
                    "sample_rate": _integer(stream.get("sample_rate")),
                    "channels": channels,
                    "output_channels": output_channels,
                    "channel_layout": stream.get("channel_layout"),
                    "bitrate": _stream_bitrate(stream),
                    "language": _stream_language(stream),
                    "title": _stream_title(stream),
                    "default": default,
                    "commentary": bool(disposition.get("comment")),
                    "descriptive": bool(disposition.get("visual_impaired")),
                    "action": "copy" if can_copy else "transcode",
                    "output_codec": HLS_AUDIO_CODEC,
                    "reason": reason,
                }
            )
        if audio_plan and not default_audio_seen:
            audio_plan[0]["default"] = True

        subtitle_plan: list[dict[str, Any]] = []
        for relative_index, stream in enumerate(subtitle_streams):
            codec = str(stream.get("codec_name") or "unknown").lower()
            disposition = _disposition(stream)
            kind = _subtitle_kind(codec)
            action = "copy" if codec == "webvtt" else "convert" if kind == "text" else "unsupported"
            entry = {
                "index": relative_index,
                "source_index": _integer(stream.get("index")),
                "codec": codec,
                "kind": kind,
                "language": _stream_language(stream),
                "title": _stream_title(stream),
                "default": bool(disposition.get("default")),
                "forced": bool(disposition.get("forced")),
                "hearing_impaired": bool(disposition.get("hearing_impaired")),
                "action": action,
                "output_codec": "webvtt" if kind == "text" else None,
            }
            subtitle_plan.append(entry)
            if kind != "text":
                warning = (
                    f"{entry['language'].upper()} {codec} subtitle stream {relative_index} is image-based or unsupported; "
                    "it is retained in the source but cannot be exposed as selectable WebVTT without OCR or burn-in"
                )
                if entry["forced"]:
                    warning = f"Forced {warning}"
                warnings.append(warning)
            elif codec in {"ass", "ssa"}:
                warnings.append(
                    f"{entry['language'].upper()} {codec} subtitle stream {relative_index} will be converted to "
                    "WebVTT; advanced positioning and styling may be lost"
                )

        sidecars: list[dict[str, Any]] = []
        for index, source_item in enumerate(subtitle_sources or []):
            path = Path(str(source_item.get("path") or ""))
            extension = path.suffix.lower().lstrip(".")
            if not extension:
                extension = str(source_item.get("format") or "").lower().lstrip(".")
            if extension not in {"ass", "srt", "ssa", "vtt"}:
                warnings.append(f"Sidecar subtitle {path.name} has unsupported format {extension or 'unknown'}")
                continue
            sidecars.append(
                {
                    "index": index,
                    "path": str(path),
                    "codec": "webvtt" if extension == "vtt" else extension,
                    "kind": "text",
                    "language": str(source_item.get("language") or "und").lower(),
                    "title": source_item.get("label") or path.stem,
                    "default": bool(source_item.get("default")),
                    "forced": bool(source_item.get("forced")),
                    "hearing_impaired": bool(source_item.get("hearing_impaired")),
                    "action": "copy" if extension == "vtt" else "convert",
                    "output_codec": "webvtt",
                    "sidecar": True,
                }
            )
            if extension in {"ass", "ssa"}:
                warnings.append(
                    f"Sidecar subtitle {path.name} will be converted to WebVTT; advanced positioning and styling may be lost"
                )

        if not video_plan and not audio_plan:
            raise RuntimeError(f"{source} has no playable audio or video streams")
        return {
            "schema_version": 1,
            "source": {
                "path": str(source),
                "format": format_data.get("format_name"),
                "duration_seconds": duration,
                "size_bytes": _integer(format_data.get("size")),
                "bitrate": _integer(format_data.get("bit_rate")),
                "start_time": _number(format_data.get("start_time")),
                "chapters": payload.get("chapters") if isinstance(payload.get("chapters"), list) else [],
            },
            "hls": {
                "segment_duration_seconds": HLS_SEGMENT_SECONDS,
                "playlist_type": "vod",
                "segment_type": "fmp4",
                "independent_segments": True,
                "video": video_plan,
                "audio": audio_plan,
                "subtitles": [*subtitle_plan, *sidecars],
            },
            "warnings": warnings,
        }

    def _package_version(
        self,
        source: Path,
        plan: dict[str, Any],
        version_context: dict[str, Any] | None = None,
    ) -> str:
        context = version_context or {}
        source_name = str(context.get("source_path") or source.resolve())
        source_identity = context.get("source_identity")
        if not isinstance(source_identity, dict):
            try:
                stat = source.stat()
                source_identity = {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns}
            except OSError:
                source_identity = {"size": None, "mtime_ns": None}
        sidecar_identity = context.get("sidecar_identity")
        if not isinstance(sidecar_identity, list):
            sidecar_identity = []
            for subtitle in plan["hls"].get("subtitles", []):
                path_value = subtitle.get("path")
                if not path_value:
                    continue
                path = Path(path_value)
                try:
                    stat = path.stat()
                    sidecar_identity.append({"path": str(path), "size": stat.st_size, "mtime_ns": stat.st_mtime_ns})
                except OSError:
                    sidecar_identity.append({"path": str(path), "missing": True})
        version_plan = context.get("plan") if isinstance(context.get("plan"), dict) else plan
        digest = hashlib.sha256(
            json.dumps(
                {
                    "package_format_version": HLS_PACKAGE_FORMAT_VERSION,
                    "source": source_name,
                    "identity": source_identity,
                    "sidecars": sidecar_identity,
                    "plan": version_plan,
                },
                sort_keys=True,
                separators=(",", ":"),
                default=str,
            ).encode("utf-8")
        ).hexdigest()
        return f"v{digest[:16]}"

    def package_version(
        self,
        source: Path,
        plan: dict[str, Any],
        *,
        version_context: dict[str, Any] | None = None,
    ) -> str:
        return self._package_version(source, plan, version_context)

    def _run_ffmpeg(
        self,
        media_id: int,
        command: list[str],
        log_path: Path,
        *,
        progress: FfmpegProgressCallback | None = None,
        timeout: float | None = None,
    ) -> None:
        self._raise_if_cancelled(media_id)
        key = (int(media_id), 0, 0, "package")
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("ab") as log:
            if progress:
                process = subprocess.Popen(
                    [command[0], "-progress", "pipe:1", "-nostats", *command[1:]],
                    stdout=subprocess.PIPE,
                    stderr=log,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                )
            else:
                process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT)
            with self._process_lock:
                self.processes[key] = process
            try:
                self._raise_if_cancelled(media_id)
            except RuntimeError:
                self._stop_process(key)
                raise
            if progress and process.stdout:
                for raw_line in process.stdout:
                    field, separator, raw_value = raw_line.strip().partition("=")
                    if not separator or field != "out_time_us":
                        continue
                    microseconds = _number(raw_value)
                    if microseconds is None:
                        continue
                    try:
                        progress(max(0.0, microseconds / 1_000_000))
                    except Exception:
                        # Progress reporting must never interrupt an otherwise healthy transcode.
                        continue
            try:
                return_code = process.wait() if timeout is None else process.wait(timeout=timeout)
            except subprocess.TimeoutExpired as exc:
                process.kill()
                process.wait()
                raise RuntimeError(f"FFmpeg timed out after {timeout} seconds") from exc
            finally:
                with self._process_lock:
                    if self.processes.get(key) is process:
                        self.processes.pop(key, None)
        if return_code != 0:
            try:
                detail = log_path.read_text(errors="ignore")[-3000:]
            except OSError:
                detail = ""
            raise RuntimeError(f"FFmpeg exited with code {return_code}: {detail.strip()}")

    def _package_thumbnail(self, media_id: int, root: Path, duration: float) -> None:
        """Generate artwork inside the conversion slot, before atomic publication."""
        destination = root / "thumbnail.jpg"
        thumbnail_input = root / ".thumbnail-input.mp4"
        seek = duration * 0.5 if duration <= 40 else max(30.0, min(duration * 0.28, duration - 10))
        try:
            # Read only the H.264 fragment containing the desired frame. HLS input
            # seeking can silently emit no frames on FFmpeg 6; output seeking over
            # a whole movie would decode its entire prefix. This bounds work to
            # one segment and supports both older workers and current FFmpeg.
            video_root = root / "video" / "source"
            elapsed = 0.0
            segment_duration = 0.0
            segment_start = 0.0
            segment = None
            for line in (video_root / "index.m3u8").read_text(encoding="utf-8").splitlines():
                if line.startswith("#EXTINF:"):
                    segment_duration = float(line.split(":", 1)[1].split(",", 1)[0])
                elif line and not line.startswith("#"):
                    segment = video_root / line
                    segment_start = elapsed
                    if seek < elapsed + segment_duration:
                        break
                    elapsed += segment_duration
            if segment is None:
                raise RuntimeError("Video playlist has no thumbnail source segment")
            with thumbnail_input.open("wb") as output:
                for source in (video_root / "init.mp4", segment):
                    with source.open("rb") as fragment:
                        shutil.copyfileobj(fragment, output)
            offset = min(max(0.0, seek - segment_start), max(0.0, segment_duration - 0.1))
            command = [
                "ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error",
                "-threads", "1", "-filter_threads", "1", "-i", str(thumbnail_input),
                "-ss", f"{offset:.3f}", "-map", "0:v:0", "-frames:v", "1", "-an", "-sn",
                "-vf", "scale=480:-2", "-threads", "1", "-y", str(destination),
            ]
            self._run_ffmpeg(media_id, command, root / "logs" / "thumbnail.log", timeout=25)
            if not destination.is_file() or destination.stat().st_size == 0:
                raise RuntimeError("FFmpeg produced no thumbnail")
        except (OSError, RuntimeError, ValueError):
            destination.unlink(missing_ok=True)
            self._raise_if_cancelled(media_id)
            # Missing artwork must not prevent an otherwise valid playback package.
            logging.getLogger(__name__).warning(
                "Thumbnail generation failed for media %s", media_id, exc_info=True
            )
        finally:
            thumbnail_input.unlink(missing_ok=True)

    def _hls_output_args(self, output_dir: Path) -> list[str]:
        return [
            "-f",
            "hls",
            "-hls_time",
            str(HLS_SEGMENT_SECONDS),
            "-hls_playlist_type",
            "vod",
            "-hls_segment_type",
            "fmp4",
            "-hls_fmp4_init_filename",
            "init.mp4",
            "-hls_flags",
            "independent_segments+temp_file",
            "-hls_segment_filename",
            str(output_dir / "segment_%05d.m4s"),
            str(output_dir / "index.m3u8"),
        ]

    def _package_video(
        self,
        media_id: int,
        source: Path,
        root: Path,
        plan: dict[str, Any],
        *,
        progress: FfmpegProgressCallback | None = None,
    ) -> None:
        output_dir = root / "video" / "source"
        output_dir.mkdir(parents=True, exist_ok=True)
        threads = max(1, int(getattr(self.settings, "playback_ffmpeg_threads", 1) or 1))
        decode_mode = getattr(self.settings, "hls_hardware_decode", "cpu")
        # Auto only selects formats supported by the T1000's H.264/HEVC
        # decoder. Other inputs can still use NVENC with software decoding.
        cuda_decode = (
            plan["action"] != "copy"
            and getattr(self.settings, "hls_video_encoder", "libx264") == "h264_nvenc"
            and (
                decode_mode == "cuda"
                or (decode_mode == "auto" and (
                    (plan.get("codec") == "hevc" and plan.get("pixel_format") in {"yuv420p", "yuv420p10le"})
                    or (plan.get("codec") == "h264" and plan.get("pixel_format") in {"yuv420p", "yuvj420p"})
                ))
            )
        )
        input_args = (
            ["-hwaccel", "cuda", "-hwaccel_device", str(self.settings.hls_nvenc_gpu),
             "-hwaccel_output_format", "cuda"] if cuda_decode else []
        )
        video_args: list[str]
        if plan["action"] == "copy":
            video_args = ["-c:v", "copy"]
        elif getattr(self.settings, "hls_video_encoder", "libx264") == "h264_nvenc":
            video_args = [
                "-c:v", "h264_nvenc",
                "-gpu", str(self.settings.hls_nvenc_gpu),
                "-preset", self.settings.hls_nvenc_preset,
                "-tune", "hq", "-rc", "vbr",
                "-cq", str(self.settings.hls_nvenc_cq), "-b:v", "0",
                *(["-vf", "scale_cuda=format=yuv420p", "-pix_fmt", "cuda"]
                  if cuda_decode else ["-pix_fmt", "yuv420p"]),
                "-profile:v", "high",
                "-forced-idr", "1", "-no-scenecut", "1",
                "-force_key_frames", f"expr:gte(t,n_forced*{HLS_SEGMENT_SECONDS})",
            ]
        else:
            preset = str(getattr(self.settings, "hls_x264_preset", "veryfast") or "veryfast")
            crf = max(0, min(51, int(getattr(self.settings, "hls_x264_crf", 20) or 20)))
            video_args = [
                "-c:v",
                "libx264",
                "-preset",
                preset,
                "-crf",
                str(crf),
                "-pix_fmt",
                "yuv420p",
                "-profile:v",
                "high",
                "-sc_threshold",
                "0",
                "-force_key_frames",
                f"expr:gte(t,n_forced*{HLS_SEGMENT_SECONDS})",
            ]
        command = [
            "ffmpeg",
            "-hide_banner",
            "-nostdin",
            "-y",
            "-threads",
            str(threads),
            *input_args,
            "-i",
            str(source),
            "-map",
            f"0:{plan['source_index']}",
            "-an",
            "-sn",
            *video_args,
            "-threads",
            str(threads),
            *self._hls_output_args(output_dir),
        ]
        if progress:
            self._run_ffmpeg(media_id, command, root / "logs" / "video.log", progress=progress)
        else:
            self._run_ffmpeg(media_id, command, root / "logs" / "video.log")

    @staticmethod
    def _audio_bitrate(channels: int | None) -> str:
        if (channels or 0) >= 6:
            return "512k"
        if (channels or 0) >= 3:
            return "320k"
        return "192k"

    def _package_audio(
        self,
        media_id: int,
        source: Path,
        root: Path,
        plan: dict[str, Any],
        *,
        progress: FfmpegProgressCallback | None = None,
    ) -> str:
        name = f"{_safe_component(plan.get('language'), 'und')}-{int(plan['index'])}"
        output_dir = root / "audio" / name
        output_dir.mkdir(parents=True, exist_ok=True)
        output_channels = _integer(plan.get("output_channels")) or _integer(plan.get("channels"))
        audio_args = (
            ["-c:a", "copy"]
            if plan["action"] == "copy"
            else [
                "-c:a",
                "aac",
                "-profile:a",
                "aac_low",
                "-b:a",
                self._audio_bitrate(output_channels),
                "-ar",
                "48000",
            ]
        )
        source_channels = _integer(plan.get("channels"))
        if plan["action"] != "copy" and output_channels == 6:
            # FFmpeg preserves 5.1(side) by emitting an AAC Program Config Element.
            # Chromium rejects that PCE in fragmented MP4, so remap to the standard
            # MPEG-4 5.1 channel configuration carried directly by AudioSpecificConfig.
            audio_args.extend(["-ac", "6", "-channel_layout", "5.1"])
        elif plan["action"] != "copy" and output_channels and output_channels != source_channels:
            audio_args.extend(["-ac", str(output_channels)])
        command = [
            "ffmpeg",
            "-hide_banner",
            "-nostdin",
            "-y",
            "-i",
            str(source),
            "-map",
            f"0:{plan['source_index']}",
            "-vn",
            "-sn",
            *audio_args,
            *self._hls_output_args(output_dir),
        ]
        if progress:
            self._run_ffmpeg(
                media_id,
                command,
                root / "logs" / f"audio-{name}.log",
                progress=progress,
            )
        else:
            self._run_ffmpeg(media_id, command, root / "logs" / f"audio-{name}.log")
        return name

    def _write_subtitle_playlist(self, output_dir: Path, duration_seconds: float) -> None:
        duration = max(0.001, duration_seconds)
        target_duration = max(1, int(math.ceil(duration)))
        (output_dir / "index.m3u8").write_text(
            "\n".join(
                [
                    "#EXTM3U",
                    "#EXT-X-VERSION:3",
                    f"#EXT-X-TARGETDURATION:{target_duration}",
                    "#EXT-X-MEDIA-SEQUENCE:0",
                    "#EXT-X-PLAYLIST-TYPE:VOD",
                    f"#EXTINF:{duration:.3f},",
                    "subtitle.vtt",
                    "#EXT-X-ENDLIST",
                    "",
                ]
            ),
            encoding="utf-8",
        )

    @staticmethod
    def _normalized_mojibake_srt_input(source: Path, root: Path) -> Path | None:
        try:
            raw = source.read_bytes()
        except OSError:
            return None
        if raw.startswith(MOJIBAKE_UTF8_BOM_SIGNATURE):
            try:
                normalized = raw.decode("utf-8").encode("cp1250").decode("utf-8-sig")
            except (UnicodeDecodeError, UnicodeEncodeError) as exc:
                raise RuntimeError(
                    f"SRT sidecar {source} begins with the malformed UTF-8 BOM signature but could not be normalized"
                ) from exc
        else:
            try:
                raw.decode("utf-8-sig")
                return None
            except UnicodeDecodeError:
                detected = from_bytes(raw, cp_isolation=SRT_FALLBACK_ENCODINGS).best()
                if detected is None or detected.chaos > 0.2:
                    raise RuntimeError(f"SRT sidecar {source} is not UTF-8 and its encoding could not be detected")
                normalized = str(detected)
                if "\ufffd" in normalized or normalized.count("-->") != raw.count(b"-->"):
                    raise RuntimeError(f"SRT sidecar {source} could not be decoded without losing subtitle cues")
        temporary = root / f".normalized-subtitle-{uuid.uuid4().hex}.srt"
        try:
            temporary.write_text(normalized, encoding="utf-8")
        except OSError as exc:
            temporary.unlink(missing_ok=True)
            raise RuntimeError(f"Could not write normalized SRT sidecar input for {source}: {exc}") from exc
        return temporary

    def _package_subtitle(
        self,
        media_id: int,
        source: Path,
        root: Path,
        plan: dict[str, Any],
        duration_seconds: float,
    ) -> str:
        name = f"{_safe_component(plan.get('language'), 'und')}-{int(plan['index'])}"
        if plan.get("sidecar"):
            name = f"sidecar-{name}"
        output_dir = root / "subtitles" / name
        output_dir.mkdir(parents=True, exist_ok=True)
        subtitle_source = Path(str(plan.get("path") or source))
        self._prepare_download_input(subtitle_source)
        temporary_subtitle: Path | None = None
        if plan.get("sidecar") and str(plan.get("codec") or "").lower() == "srt":
            self._raise_if_cancelled(media_id)
            temporary_subtitle = self._normalized_mojibake_srt_input(subtitle_source, root)
            if temporary_subtitle is not None:
                subtitle_source = temporary_subtitle
        command = ["ffmpeg", "-hide_banner", "-nostdin", "-y"]
        if plan.get("sidecar"):
            demuxer = HLS_SIDECAR_SUBTITLE_DEMUXERS.get(str(plan.get("codec") or "").lower())
            if demuxer:
                command.extend(["-f", demuxer])
        command.extend(["-i", str(subtitle_source)])
        if not plan.get("sidecar"):
            command.extend(["-map", f"0:{plan['source_index']}"])
        command.extend(["-c:s", "webvtt", str(output_dir / "subtitle.vtt")])
        try:
            self._run_ffmpeg(media_id, command, root / "logs" / f"subtitle-{name}.log")
        finally:
            if temporary_subtitle is not None:
                temporary_subtitle.unlink(missing_ok=True)
        self._write_subtitle_playlist(output_dir, duration_seconds)
        return name

    @staticmethod
    def _playlist_media_stats(playlist: Path) -> tuple[int, int]:
        try:
            lines = playlist.read_text(encoding="utf-8").splitlines()
        except OSError:
            return 0, 0
        duration: float | None = None
        total_bytes = 0
        total_duration = 0.0
        peaks: list[float] = []
        for line in lines:
            line = line.strip()
            if line.startswith("#EXTINF:"):
                duration = _number(line.removeprefix("#EXTINF:").split(",", 1)[0])
                continue
            if not line or line.startswith("#") or duration is None:
                continue
            try:
                size = (playlist.parent / line).stat().st_size
            except OSError:
                duration = None
                continue
            total_bytes += size
            total_duration += duration
            if duration > 0:
                peaks.append(size * 8 / duration)
            duration = None
        average = int(total_bytes * 8 / total_duration) if total_duration > 0 else 0
        peak = int(max(peaks, default=average))
        return average, peak

    @staticmethod
    def _h264_codec_attribute(init_path: Path) -> str:
        """Return the exact RFC 6381 codec string carried by an AVC init segment."""
        try:
            payload = init_path.read_bytes()
        except OSError as exc:
            raise RuntimeError("HLS video init segment could not be read") from exc
        marker = payload.find(b"avcC")
        if marker < 4 or marker + 8 > len(payload):
            raise RuntimeError("HLS video init segment has no AVC decoder configuration")
        box_size = int.from_bytes(payload[marker - 4 : marker], "big")
        if box_size < 12 or marker - 4 + box_size > len(payload) or payload[marker + 4] != 1:
            raise RuntimeError("HLS video init segment has an invalid AVC decoder configuration")
        profile, compatibility, level = payload[marker + 5 : marker + 8]
        return f"avc1.{profile:02x}{compatibility:02x}{level:02x}"

    def _write_master(
        self,
        root: Path,
        plan: dict[str, Any],
        audio_names: list[str],
        subtitle_names: list[str],
    ) -> None:
        hls_plan = plan["hls"]
        audio_plans = hls_plan["audio"]
        subtitle_plans = [item for item in hls_plan["subtitles"] if item.get("kind") == "text" and item.get("action") != "unsupported"]
        lines = ["#EXTM3U", f"#EXT-X-VERSION:{HLS_VERSION}", "#EXT-X-INDEPENDENT-SEGMENTS"]
        for index, (audio, name) in enumerate(zip(audio_plans, audio_names)):
            label = audio.get("title") or audio.get("language") or f"Audio {index + 1}"
            channels = _integer(audio.get("output_channels")) or _integer(audio.get("channels"))
            attributes = [
                "TYPE=AUDIO",
                'GROUP-ID="audio"',
                f'NAME="{_quote_attribute(label)}"',
                f'LANGUAGE="{_quote_attribute(audio.get("language") or "und")}"',
                f"DEFAULT={'YES' if audio.get('default') else 'NO'}",
                "AUTOSELECT=YES",
                f'URI="audio/{name}/index.m3u8"',
            ]
            if channels:
                attributes.append(f'CHANNELS="{channels}"')
            if audio.get("descriptive"):
                attributes.append('CHARACTERISTICS="public.accessibility.describes-video"')
            lines.append(f"#EXT-X-MEDIA:{','.join(attributes)}")
        for index, (subtitle, name) in enumerate(zip(subtitle_plans, subtitle_names)):
            label = subtitle.get("title") or subtitle.get("language") or f"Subtitle {index + 1}"
            characteristics: list[str] = []
            if subtitle.get("forced"):
                characteristics.append("public.accessibility.transcribes-spoken-dialog")
            if subtitle.get("hearing_impaired"):
                characteristics.append("public.accessibility.describes-music-and-sound")
            attributes = [
                "TYPE=SUBTITLES",
                'GROUP-ID="subs"',
                f'NAME="{_quote_attribute(label)}"',
                f'LANGUAGE="{_quote_attribute(subtitle.get("language") or "und")}"',
                f"DEFAULT={'YES' if subtitle.get('default') else 'NO'}",
                "AUTOSELECT=YES",
                f"FORCED={'YES' if subtitle.get('forced') else 'NO'}",
                f'URI="subtitles/{name}/index.m3u8"',
            ]
            if characteristics:
                attributes.append(f'CHARACTERISTICS="{",".join(characteristics)}"')
            lines.append(f"#EXT-X-MEDIA:{','.join(attributes)}")

        audio_average = 0
        audio_peak = 0
        for name in audio_names:
            average, peak = self._playlist_media_stats(root / "audio" / name / "index.m3u8")
            audio_average = max(audio_average, average)
            audio_peak = max(audio_peak, peak)
        video = hls_plan.get("video")
        if video:
            video_average, video_peak = self._playlist_media_stats(root / "video" / "source" / "index.m3u8")
            average_bandwidth = max(1, video_average + audio_average)
            bandwidth = max(average_bandwidth, int((video_peak + audio_peak) * 1.1))
            codecs = [self._h264_codec_attribute(root / "video" / "source" / "init.mp4")]
            if audio_names:
                codecs.append("mp4a.40.2")
            attributes = [f"BANDWIDTH={bandwidth}", f"AVERAGE-BANDWIDTH={average_bandwidth}", f'CODECS="{",".join(codecs)}"']
            width = _integer(video.get("width"))
            height = _integer(video.get("height"))
            if width and height:
                attributes.append(f"RESOLUTION={width}x{height}")
            frame_rate = _number(video.get("frame_rate"))
            if frame_rate:
                attributes.append(f"FRAME-RATE={frame_rate:.3f}")
            if audio_names:
                attributes.append('AUDIO="audio"')
            if subtitle_names:
                attributes.append('SUBTITLES="subs"')
            lines.extend([f"#EXT-X-STREAM-INF:{','.join(attributes)}", "video/source/index.m3u8"])
        elif audio_names:
            default_index = next((index for index, item in enumerate(audio_plans) if item.get("default")), 0)
            name = audio_names[default_index]
            average, peak = self._playlist_media_stats(root / "audio" / name / "index.m3u8")
            lines.extend(
                [
                    f'#EXT-X-STREAM-INF:BANDWIDTH={max(peak, average, 1)},AVERAGE-BANDWIDTH={max(average, 1)},CODECS="mp4a.40.2"',
                    f"audio/{name}/index.m3u8",
                ]
            )
        (root / "master.m3u8").write_text("\n".join([*lines, ""]), encoding="utf-8")

    @staticmethod
    def _playlist_references(playlist: Path) -> list[str]:
        references: list[str] = []
        for raw_line in playlist.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            if line.startswith("#EXT-X-MAP:") or line.startswith("#EXT-X-MEDIA:"):
                match = re.search(r'URI="([^"]+)"', line)
                if match:
                    references.append(match.group(1))
            elif not line.startswith("#"):
                references.append(line)
        return references

    def validate_package(self, root: Path, *, probe_streams: bool = True) -> dict[str, Any]:
        master = root / "master.m3u8"
        if not master.is_file():
            raise RuntimeError("HLS package has no master playlist")
        master_text = master.read_text(encoding="utf-8")
        if "#EXT-X-STREAM-INF:" not in master_text:
            raise RuntimeError("HLS master playlist has no playable variant")
        video_init = root / "video" / "source" / "init.mp4"
        if video_init.is_file():
            exact_video_codec = self._h264_codec_attribute(video_init)
            declared_codecs = [
                codec.strip().lower()
                for value in re.findall(r'^#EXT-X-STREAM-INF:[^\n]*CODECS="([^"]+)"', master_text, re.MULTILINE)
                for codec in value.split(",")
            ]
            if exact_video_codec.lower() not in declared_codecs:
                raise RuntimeError(
                    f"HLS master declares the wrong H.264 codec; expected {exact_video_codec}"
                )
        audio_channels = [
            int(match.group(1))
            for match in re.finditer(
            r'^#EXT-X-MEDIA:TYPE=AUDIO,[^\n]*CHANNELS="(\d+)(?:/[^\"]*)?"',
            master_text,
            re.MULTILINE,
            )
        ]
        for channels in audio_channels:
            if channels > 6:
                raise RuntimeError(
                    f"HLS audio rendition declares {channels} channels; browser-safe playback supports at most 5.1"
                )
        if 6 in audio_channels:
            for init_path in sorted((root / "audio").glob("*/init.mp4")) if (root / "audio").exists() else []:
                stream = self._probe_first_stream(init_path, "a:0")
                channels = _integer(stream.get("channels")) or 0
                channel_layout = str(stream.get("channel_layout") or "").lower()
                if channels == 6 and channel_layout != "5.1":
                    raise RuntimeError(
                        "HLS audio init segment uses a nonstandard 5.1 channel configuration that Chromium rejects"
                    )
        playlists = [master]
        visited: set[Path] = set()
        # A worker renames its completed copy into staging before publication.
        # Resolve each immutable parent once, rather than walking the same NAS
        # path for every segment and resolving the package root twice per file.
        resolved_root = root.resolve()
        resolved_parents: dict[Path, Path] = {}
        while playlists:
            playlist = playlists.pop()
            if playlist in visited:
                continue
            visited.add(playlist)
            for reference in self._playlist_references(playlist):
                unresolved = playlist.parent / reference
                parent = unresolved.parent
                if parent not in resolved_parents:
                    resolved_parents[parent] = parent.resolve()
                target = resolved_parents[parent] / unresolved.name
                try:
                    target.relative_to(resolved_root)
                except ValueError as exc:
                    raise RuntimeError(f"HLS playlist escapes its package root: {reference}") from exc
                try:
                    metadata = target.lstat()
                    if stat.S_ISLNK(metadata.st_mode):
                        target = target.resolve()
                        try:
                            target.relative_to(resolved_root)
                        except ValueError as exc:
                            raise RuntimeError(f"HLS playlist escapes its package root: {reference}") from exc
                        metadata = target.stat()
                    valid = stat.S_ISREG(metadata.st_mode) and metadata.st_size > 0
                except OSError:
                    valid = False
                if not valid:
                    raise RuntimeError(f"HLS playlist references missing or empty asset: {target.relative_to(root)}")
                if target.suffix == ".m3u8":
                    playlists.append(target)
        media_playlists = [path for path in visited if path != master]
        if not media_playlists:
            raise RuntimeError("HLS package has no media playlists")
        for playlist in media_playlists:
            text = playlist.read_text(encoding="utf-8")
            if "#EXT-X-ENDLIST" not in text or "#EXT-X-PLAYLIST-TYPE:VOD" not in text:
                raise RuntimeError(f"HLS media playlist is not finalized VOD: {playlist.relative_to(root)}")
            target_match = re.search(r"^#EXT-X-TARGETDURATION:(\d+)\s*$", text, re.MULTILINE)
            if not target_match or int(target_match.group(1)) < 1:
                raise RuntimeError(f"HLS media playlist has an invalid target duration: {playlist.relative_to(root)}")
        probed: dict[str, list[str]] = {}
        if probe_streams:
            for relative, expected in [("video/source/index.m3u8", "h264")]:
                playlist = root / relative
                if not playlist.exists():
                    continue
                codecs = self._probe_playlist_codecs(playlist)
                if expected not in codecs:
                    raise RuntimeError(f"HLS video playlist does not contain {expected}: {codecs}")
                probed[relative] = codecs
            for playlist in sorted((root / "audio").glob("*/index.m3u8")) if (root / "audio").exists() else []:
                codecs = self._probe_playlist_codecs(playlist)
                if "aac" not in codecs:
                    raise RuntimeError(f"HLS audio playlist does not contain AAC: {codecs}")
                probed[str(playlist.relative_to(root))] = codecs
        return {"playlists": len(media_playlists) + 1, "streams": probed}

    @staticmethod
    def _probe_first_stream(path: Path, selector: str) -> dict[str, Any]:
        try:
            result = subprocess.run(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-select_streams",
                    selector,
                    "-show_entries",
                    "stream=codec_name,channels,channel_layout",
                    "-of",
                    "json",
                    str(path),
                ],
                check=False,
                text=True,
                capture_output=True,
                timeout=30,
            )
            payload = json.loads(result.stdout or "{}") if result.returncode == 0 else {}
        except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
            payload = {}
        streams = payload.get("streams", [])
        return streams[0] if streams and isinstance(streams[0], dict) else {}

    @staticmethod
    def _probe_playlist_codecs(playlist: Path) -> list[str]:
        try:
            result = subprocess.run(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-show_entries",
                    "stream=codec_name",
                    "-of",
                    "json",
                    str(playlist),
                ],
                check=False,
                text=True,
                capture_output=True,
                timeout=30,
            )
            payload = json.loads(result.stdout or "{}") if result.returncode == 0 else {}
        except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
            payload = {}
        return [
            str(stream.get("codec_name"))
            for stream in payload.get("streams", [])
            if isinstance(stream, dict) and stream.get("codec_name")
        ]

    def _publish_current(self, media_id: int, version: str) -> None:
        root = self.media_root(media_id)
        root.mkdir(parents=True, exist_ok=True)
        temporary = root / f".current-{uuid.uuid4().hex}.json"
        temporary.write_text(json.dumps({"version": version}, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(temporary, self.current_pointer_path(media_id))

    def publish_staged_package(self, media_id: int, version: str, staged_root: Path) -> dict[str, Any]:
        if not re.fullmatch(r"v[0-9a-f]{16}", version):
            raise ValueError("Invalid HLS version")
        media_id = int(media_id)
        staged_root = staged_root.resolve()
        with self._media_lock(media_id):
            metadata_path = staged_root / "package.json"
            try:
                metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise RuntimeError("Staged HLS package has invalid package metadata") from exc
            if str(metadata.get("version") or "") != version:
                raise RuntimeError("Staged HLS package version does not match the lease")
            if _integer(metadata.get("package_format_version")) != HLS_PACKAGE_FORMAT_VERSION:
                raise RuntimeError("Staged HLS package format is not supported by this server")
            validation = self.validate_package(staged_root)
            final_root = self.version_dir(media_id, version)
            final_root.parent.mkdir(parents=True, exist_ok=True)
            if final_root.exists():
                self.validate_package(final_root)
                shutil.rmtree(staged_root, ignore_errors=True)
            else:
                os.replace(staged_root, final_root)
            self._publish_current(media_id, version)
            self._remember_published_package(media_id, version)
            return validation

    def package(
        self,
        media_id: int,
        source: Path,
        *,
        probe: dict[str, Any] | None = None,
        plan: dict[str, Any] | None = None,
        subtitle_sources: list[dict[str, Any]] | None = None,
        progress: ProgressCallback | None = None,
        version_context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        media_id = int(media_id)
        source = source.resolve()
        with self._media_lock(media_id):
            self._raise_if_cancelled(media_id)
            self._prepare_download_input(source)
            source_probe = probe or self.probe_source(source, media_id=media_id)
            self._raise_if_cancelled(media_id)
            processing_plan = plan or self.build_plan(source, source_probe, subtitle_sources=subtitle_sources)
            self._raise_if_cancelled(media_id)
            version = self._package_version(source, processing_plan, version_context)
            final_root = self.version_dir(media_id, version)
            if final_root.exists():
                self.validate_package(final_root)
                self._publish_current(media_id, version)
                self._remember_published_package(media_id, version)
                return {
                    "status": "ready",
                    "mode": "cached",
                    "media_id": media_id,
                    "version": version,
                    "manifest": f"{version}/master.m3u8",
                    "plan": processing_plan,
                }

            processing_root = self.settings.transcode_dir / ".processing"
            processing_root.mkdir(parents=True, exist_ok=True)
            temporary_root = processing_root / f"{media_id}-{version}-{uuid.uuid4().hex}"
            temporary_root.mkdir(parents=True)
            hls_plan = processing_plan["hls"]
            generate_thumbnail = bool(hls_plan.get("video") and getattr(self.settings, "generate_art", True))
            work_items = (1 if hls_plan.get("video") else 0) + len(hls_plan.get("audio", [])) + len(
                [item for item in hls_plan.get("subtitles", []) if item.get("kind") == "text" and item.get("action") != "unsupported"]
            ) + int(generate_thumbnail)
            duration = float(processing_plan["source"].get("duration_seconds") or 0)
            completed = 0

            def ffmpeg_progress(stage: str, completed_items: int) -> FfmpegProgressCallback | None:
                if not progress or duration <= 0:
                    return None

                def report_seconds(seconds: float) -> None:
                    progress(stage, completed_items, work_items, seconds, duration)

                return report_seconds

            try:
                if progress:
                    progress("processing", completed, max(1, work_items), None, None)
                if hls_plan.get("video"):
                    self._raise_if_cancelled(media_id)
                    self._package_video(
                        media_id,
                        source,
                        temporary_root,
                        hls_plan["video"],
                        progress=ffmpeg_progress("video", completed),
                    )
                    completed += 1
                    if progress:
                        progress("video", completed, work_items, None, None)
                audio_names: list[str] = []
                for audio in hls_plan.get("audio", []):
                    self._raise_if_cancelled(media_id)
                    audio_names.append(
                        self._package_audio(
                            media_id,
                            source,
                            temporary_root,
                            audio,
                            progress=ffmpeg_progress("audio", completed),
                        )
                    )
                    completed += 1
                    if progress:
                        progress("audio", completed, work_items, None, None)
                subtitle_names: list[str] = []
                for subtitle in hls_plan.get("subtitles", []):
                    if subtitle.get("kind") != "text" or subtitle.get("action") == "unsupported":
                        continue
                    self._raise_if_cancelled(media_id)
                    subtitle_names.append(self._package_subtitle(media_id, source, temporary_root, subtitle, duration))
                    completed += 1
                    if progress:
                        progress("subtitles", completed, work_items, None, None)
                self._write_master(temporary_root, processing_plan, audio_names, subtitle_names)
                if generate_thumbnail:
                    self._package_thumbnail(media_id, temporary_root, duration)
                    completed += 1
                    if progress:
                        progress("thumbnail", completed, work_items, None, None)
                (temporary_root / "probe.json").write_text(
                    json.dumps(source_probe, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8"
                )
                (temporary_root / "plan.json").write_text(
                    json.dumps(processing_plan, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8"
                )
                validation = self.validate_package(temporary_root)
                (temporary_root / "package.json").write_text(
                    json.dumps(
                        {
                            "version": version,
                            "package_format_version": HLS_PACKAGE_FORMAT_VERSION,
                            "validation": validation,
                        },
                        indent=2,
                        sort_keys=True,
                    )
                    + "\n",
                    encoding="utf-8",
                )
                final_root.parent.mkdir(parents=True, exist_ok=True)
                if final_root.exists():
                    shutil.rmtree(temporary_root)
                else:
                    os.replace(temporary_root, final_root)
                self._publish_current(media_id, version)
                self._remember_published_package(media_id, version)
                if progress:
                    progress("ready", work_items, work_items, None, None)
                return {
                    "status": "ready",
                    "mode": "remux" if (hls_plan.get("video") or {}).get("action") == "copy" else "transcode",
                    "media_id": media_id,
                    "version": version,
                    "manifest": f"{version}/master.m3u8",
                    "plan": processing_plan,
                    "validation": validation,
                }
            except Exception:
                shutil.rmtree(temporary_root, ignore_errors=True)
                raise
