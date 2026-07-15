from __future__ import annotations

import json
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest


class DummySettings:
    def __init__(self, transcode_dir: Path):
        self.transcode_dir = transcode_dir


def require_ffmpeg() -> None:
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg and ffprobe are required for playback regression tests")


def run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, check=True, text=True, capture_output=True, **kwargs)


def make_problem_video(
    tmp_path: Path,
    duration: int = 18,
    audio_languages: tuple[str, ...] = ("eng",),
    embedded_subtitle: bool = False,
) -> Path:
    require_ffmpeg()
    source = tmp_path / "problem-ac3-high10.mkv"
    command = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"testsrc2=size=640x360:rate=24:duration={duration}",
    ]
    for index in range(len(audio_languages)):
        command.extend(
            ["-f", "lavfi", "-i", f"sine=frequency={440 + index * 440}:sample_rate=48000:duration={duration}"]
        )
    if embedded_subtitle:
        subtitle_source = tmp_path / "embedded.eng.srt"
        subtitle_source.write_text(
            "1\n00:00:00,000 --> 00:00:03,000\nEmbedded opening subtitle\n\n"
            "2\n00:00:10,000 --> 00:00:14,000\nEmbedded seeked subtitle\n",
            encoding="utf-8",
        )
        command.extend(["-i", str(subtitle_source)])
    command.extend(["-map", "0:v:0"])
    for index in range(len(audio_languages)):
        command.extend(["-map", f"{index + 1}:a:0"])
    if embedded_subtitle:
        command.extend(["-map", f"{len(audio_languages) + 1}:s:0"])
    command.extend(
        [
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p10le",
            "-profile:v",
            "high10",
            "-preset",
            "ultrafast",
            "-g",
            "48",
            "-c:a",
            "ac3",
            "-b:a",
            "192k",
        ]
    )
    for index, language in enumerate(audio_languages):
        command.extend([f"-metadata:s:a:{index}", f"language={language}"])
    if embedded_subtitle:
        command.extend(
            [
                "-c:s",
                "srt",
                "-metadata:s:s:0",
                "language=eng",
                "-metadata:s:s:0",
                "title=Embedded English",
                "-disposition:s:0",
                "default",
            ]
        )
    command.append(str(source))
    run(command)
    return source


def wait_for_file(path: Path, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists() and path.stat().st_size > 0:
            return
        time.sleep(0.1)
    raise AssertionError(f"{path} was not created within {timeout:.1f}s")


def first_segment_path(manifest: Path) -> Path:
    for line in manifest.read_text(errors="ignore").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            return manifest.parent / line
    raise AssertionError(f"{manifest} has no media segments")


def probe_streams(path: Path) -> list[dict[str, Any]]:
    probe = run(["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(path)])
    return json.loads(probe.stdout)["streams"]


def probe_media_summary(path: Path) -> dict[str, Any]:
    require_ffmpeg()
    probe = run(["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path)])
    payload = json.loads(probe.stdout)
    audio_tracks = []
    subtitle_tracks = []
    audio_index = 0
    for stream in payload.get("streams", []):
        if stream.get("codec_type") != "audio":
            continue
        tags = stream.get("tags") or {}
        language = tags.get("language") or "und"
        codec = stream.get("codec_name") or ""
        channels = stream.get("channels")
        label_parts = [
            str(language).upper() if language and language != "und" else "",
            str(codec).upper() if codec else "",
            f"{channels}ch" if channels else "",
        ]
        audio_tracks.append(
            {
                "index": audio_index,
                "stream_index": stream.get("index"),
                "codec": codec,
                "language": language,
                "channels": channels,
                "default": bool((stream.get("disposition") or {}).get("default")),
                "label": " · ".join(part for part in label_parts if part),
            }
        )
        audio_index += 1
    for stream in payload.get("streams", []):
        if stream.get("codec_type") != "subtitle":
            continue
        tags = stream.get("tags") or {}
        disposition = stream.get("disposition") or {}
        codec = str(stream.get("codec_name") or "unknown").lower()
        kind = (
            "text"
            if codec in {"ass", "mov_text", "ssa", "subrip", "text", "webvtt"}
            else "image"
            if codec in {"dvb_subtitle", "dvd_subtitle", "hdmv_pgs_subtitle", "pgssub", "xsub"}
            else "unsupported"
        )
        title = tags.get("title") or tags.get("TITLE")
        language = tags.get("language") or tags.get("LANGUAGE") or "und"
        track = {
            "index": len(subtitle_tracks),
            "stream_index": stream.get("index"),
            "codec": codec,
            "kind": kind,
            "language": language,
            "title": title,
            "default": bool(disposition.get("default")),
            "forced": bool(disposition.get("forced")),
            "hearing_impaired": bool(disposition.get("hearing_impaired")),
        }
        label_parts = [
            str(title or "").strip(),
            str(language).upper() if language and str(language).lower() != "und" else "",
            codec.upper() if codec else "",
            "Forced" if track["forced"] else "",
        ]
        track["label"] = " · ".join(part for part in label_parts if part) or f"Subtitle {len(subtitle_tracks) + 1}"
        subtitle_tracks.append({key: value for key, value in track.items() if value not in {None, ""}})
    duration = 0.0
    try:
        duration = float((payload.get("format") or {}).get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0.0
    return {
        "duration_seconds": duration,
        "size_bytes": int((payload.get("format") or {}).get("size") or path.stat().st_size),
        "audio_tracks": audio_tracks,
        "subtitle_tracks": subtitle_tracks,
    }


def assert_browser_safe_segment(segment: Path) -> None:
    wait_for_file(segment)
    probe_target = playable_segment_probe_target(segment)
    streams = probe_streams(probe_target)
    video = next(stream for stream in streams if stream["codec_type"] == "video")
    audio = next(stream for stream in streams if stream["codec_type"] == "audio")
    assert video["codec_name"] == "h264"
    assert video["pix_fmt"] == "yuv420p"
    assert int(video["width"]) > 0
    assert int(video["height"]) > 0
    assert audio["codec_name"] == "aac"
    assert int(audio["channels"]) == 2
    assert_decoded_frame_is_visible(probe_target)


def playable_segment_probe_target(segment: Path) -> Path:
    if segment.suffix != ".m4s":
        return segment
    init = segment.parent / "init.mp4"
    wait_for_file(init)
    combined = segment.with_suffix(".probe.mp4")
    combined.write_bytes(init.read_bytes() + segment.read_bytes())
    return combined


def assert_decoded_frame_is_visible(segment: Path) -> None:
    decoded = subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(segment),
            "-frames:v",
            "1",
            "-vf",
            "scale=16:16,format=gray",
            "-f",
            "rawvideo",
            "-",
        ],
        check=True,
        capture_output=True,
    )
    pixels = decoded.stdout
    assert len(pixels) == 256
    mean_luma = sum(pixels) / len(pixels)
    assert mean_luma > 10
    assert max(pixels) - min(pixels) > 5
