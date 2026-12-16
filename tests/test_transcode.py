from __future__ import annotations

import io
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from hometv.transcode import HLS_SEGMENT_SECONDS, HlsManager


class DummySettings:
    def __init__(self, transcode_dir: Path):
        self.transcode_dir = transcode_dir
        self.playback_ffmpeg_threads = 2
        self.hls_x264_preset = "ultrafast"
        self.hls_x264_crf = 20


def require_ffmpeg() -> None:
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg and ffprobe are required")


def run(command: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, check=True, text=True, capture_output=True)


def test_run_ffmpeg_reports_machine_readable_output_time(tmp_path: Path, monkeypatch) -> None:
    manager = HlsManager(DummySettings(tmp_path))  # type: ignore[arg-type]
    popen_calls: list[tuple[list[str], dict]] = []

    class FakeProcess:
        stdout = io.StringIO(
            "\n".join(
                [
                    "frame=12",
                    "out_time_us=1500000",
                    "progress=continue",
                    "out_time_us=N/A",
                    "out_time_us=3250000",
                    "progress=end",
                    "",
                ]
            )
        )

        @staticmethod
        def wait() -> int:
            return 0

    def fake_popen(command, **kwargs):
        popen_calls.append((command, kwargs))
        return FakeProcess()

    monkeypatch.setattr("hometv.transcode.subprocess.Popen", fake_popen)
    reported_seconds: list[float] = []

    manager._run_ffmpeg(
        7,
        ["ffmpeg", "-hide_banner", "-i", "/media/movie.mkv", "/tmp/output.m3u8"],
        tmp_path / "video.log",
        progress=reported_seconds.append,
    )

    command, kwargs = popen_calls[0]
    assert command[:5] == ["ffmpeg", "-progress", "pipe:1", "-nostats", "-hide_banner"]
    assert kwargs["stdout"] is subprocess.PIPE
    assert kwargs["text"] is True
    assert reported_seconds == [1.5, 3.25]
    assert not manager.processes


def test_run_ffmpeg_reports_real_partial_progress(tmp_path: Path) -> None:
    require_ffmpeg()
    manager = HlsManager(DummySettings(tmp_path))  # type: ignore[arg-type]
    reported_seconds: list[float] = []

    manager._run_ffmpeg(
        8,
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=64x64:rate=24:duration=1",
            "-f",
            "null",
            "-",
        ],
        tmp_path / "ffmpeg.log",
        progress=reported_seconds.append,
    )

    assert reported_seconds
    # FFmpeg reports the timestamp of the last emitted frame rather than the
    # requested source duration. At 24 fps, a one-second source can therefore
    # finish at 23/24s (0.958333) on some FFmpeg builds.
    assert max(reported_seconds) >= 0.9


def test_probe_source_retries_a_transient_timeout(tmp_path: Path, monkeypatch) -> None:
    manager = HlsManager(DummySettings(tmp_path))  # type: ignore[arg-type]
    calls = 0
    sleeps: list[int] = []

    def fake_run(command, **kwargs):
        nonlocal calls
        calls += 1
        assert command[0] == "ffprobe"
        assert kwargs["timeout"] == 60
        if calls == 1:
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        return subprocess.CompletedProcess(command, 0, stdout='{"format":{"duration":"1"}}', stderr="")

    monkeypatch.setattr("hometv.transcode.subprocess.run", fake_run)
    monkeypatch.setattr("hometv.transcode.time.sleep", sleeps.append)

    assert manager.probe_source(tmp_path / "source.mkv")["format"]["duration"] == "1"
    assert calls == 2
    assert sleeps == [2]


def test_probe_source_reports_exhausted_timeout_retries(tmp_path: Path, monkeypatch) -> None:
    manager = HlsManager(DummySettings(tmp_path))  # type: ignore[arg-type]
    calls = 0

    def always_timeout(command, **kwargs):
        nonlocal calls
        calls += 1
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr("hometv.transcode.subprocess.run", always_timeout)
    monkeypatch.setattr("hometv.transcode.time.sleep", lambda _seconds: None)

    with pytest.raises(RuntimeError, match="timed out.*after 2 attempts"):
        manager.probe_source(tmp_path / "source.mkv")
    assert calls == 2


def test_probe_source_does_not_retry_after_cancellation(tmp_path: Path, monkeypatch) -> None:
    manager = HlsManager(DummySettings(tmp_path))  # type: ignore[arg-type]
    calls = 0
    sleeps: list[int] = []

    def cancel_during_probe(command, **kwargs):
        nonlocal calls
        calls += 1
        manager.request_cancel(42)
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr("hometv.transcode.subprocess.run", cancel_during_probe)
    monkeypatch.setattr("hometv.transcode.time.sleep", sleeps.append)

    with pytest.raises(RuntimeError, match="yielded to an on-demand playback request"):
        manager.probe_source(tmp_path / "source.mkv", media_id=42)
    assert calls == 1
    assert sleeps == []


def test_probe_source_stops_after_success_when_cancelled_during_probe(tmp_path: Path, monkeypatch) -> None:
    manager = HlsManager(DummySettings(tmp_path))  # type: ignore[arg-type]

    def cancel_before_success(command, **_kwargs):
        manager.request_cancel(42)
        return subprocess.CompletedProcess(command, 0, stdout='{"format":{}}', stderr="")

    monkeypatch.setattr("hometv.transcode.subprocess.run", cancel_before_success)

    with pytest.raises(RuntimeError, match="yielded to an on-demand playback request"):
        manager.probe_source(tmp_path / "source.mkv", media_id=42)


def make_source(
    path: Path,
    *,
    duration: int = 9,
    pixel_format: str = "yuv420p",
    profile: str = "high",
    gop: int = 96,
    audio_codecs: tuple[str, ...] = ("aac", "ac3"),
    audio_channel_layout: str | None = None,
) -> Path:
    require_ffmpeg()
    command = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"testsrc2=size=320x180:rate=24:duration={duration}",
    ]
    for index in range(len(audio_codecs)):
        audio_source = (
            f"anullsrc=channel_layout={audio_channel_layout}:sample_rate=48000:duration={duration}"
            if audio_channel_layout
            else f"sine=frequency={440 + index * 440}:sample_rate=48000:duration={duration}"
        )
        command.extend(["-f", "lavfi", "-i", audio_source])
    command.extend(["-map", "0:v:0"])
    for index in range(len(audio_codecs)):
        command.extend(["-map", f"{index + 1}:a:0"])
    command.extend(
        [
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            pixel_format,
            "-profile:v",
            profile,
            "-g",
            str(gop),
            "-keyint_min",
            str(gop),
            "-sc_threshold",
            "0",
        ]
    )
    for index, codec in enumerate(audio_codecs):
        command.extend([f"-c:a:{index}", codec, f"-metadata:s:a:{index}", f"language={'eng' if index == 0 else 'pol'}"])
    command.append(str(path))
    run(command)
    return path


def probe_codecs(path: Path) -> list[str]:
    result = run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_name", "-of", "json", str(path)])
    return [stream["codec_name"] for stream in json.loads(result.stdout)["streams"]]


def avc_codec_from_init(path: Path) -> str:
    payload = path.read_bytes()
    marker = payload.index(b"avcC")
    profile, compatibility, level = payload[marker + 5 : marker + 8]
    return f"avc1.{profile:02x}{compatibility:02x}{level:02x}"


def combined_first_segment(playlist: Path) -> Path:
    init_name = "init.mp4"
    segment_name = ""
    for line in playlist.read_text(encoding="utf-8").splitlines():
        if line.startswith("#EXT-X-MAP:"):
            init_name = line.split('URI="', 1)[1].split('"', 1)[0]
        elif line and not line.startswith("#"):
            segment_name = line
            break
    assert segment_name
    combined = playlist.parent / "combined.mp4"
    combined.write_bytes((playlist.parent / init_name).read_bytes() + (playlist.parent / segment_name).read_bytes())
    return combined


def test_processing_plan_copies_only_compatible_streams(tmp_path, monkeypatch) -> None:
    manager = HlsManager(DummySettings(tmp_path))  # type: ignore[arg-type]
    monkeypatch.setattr(manager, "keyframes_are_segmentable", lambda *args, **kwargs: (True, {"sampled": []}))
    probe = {
        "format": {"duration": "120", "format_name": "matroska"},
        "streams": [
            {
                "index": 0,
                "codec_type": "video",
                "codec_name": "h264",
                "pix_fmt": "yuv420p",
                "profile": "High",
                "level": 40,
                "field_order": "progressive",
                "width": 1920,
                "height": 1080,
            },
            {
                "index": 1,
                "codec_type": "audio",
                "codec_name": "aac",
                "profile": "LC",
                "sample_rate": "48000",
                "channels": 2,
                "tags": {"language": "eng"},
                "disposition": {"default": 1},
            },
            {
                "index": 2,
                "codec_type": "audio",
                "codec_name": "flac",
                "sample_rate": "48000",
                "channels": 6,
                "tags": {"language": "pol"},
            },
        ],
    }

    plan = manager.build_plan(Path("/media/movie.mkv"), probe)

    assert plan["hls"]["video"]["action"] == "copy"
    assert [track["action"] for track in plan["hls"]["audio"]] == ["copy", "transcode"]
    assert [track["language"] for track in plan["hls"]["audio"]] == ["eng", "pol"]
    assert plan["hls"]["audio"][0]["default"] is True


def test_seven_channel_aac_is_downmixed_to_browser_safe_5_1(tmp_path, monkeypatch) -> None:
    manager = HlsManager(DummySettings(tmp_path / "hls"))  # type: ignore[arg-type]
    probe = {
        "format": {"duration": "120", "format_name": "matroska"},
        "streams": [
            {
                "index": 1,
                "codec_type": "audio",
                "codec_name": "aac",
                "profile": "LC",
                "sample_rate": "48000",
                "channels": 7,
                "channel_layout": "6.1(back)",
                "tags": {"language": "eng"},
                "disposition": {"default": 1},
            }
        ],
    }

    plan = manager.build_plan(Path("/media/movie.mkv"), probe)
    audio = plan["hls"]["audio"][0]

    assert audio["action"] == "transcode"
    assert audio["channels"] == 7
    assert audio["output_channels"] == 6
    assert audio["reason"] == "7-channel AAC requires a browser-safe 5.1 rendition"

    commands: list[list[str]] = []
    monkeypatch.setattr(manager, "_run_ffmpeg", lambda _media_id, command, _log: commands.append(command))
    root = tmp_path / "stage"
    manager._package_audio(1, Path("/media/movie.mkv"), root, audio)

    command = commands[0]
    assert command[command.index("-c:a") + 1] == "aac"
    assert command[command.index("-ac") + 1] == "6"
    assert command[command.index("-channel_layout") + 1] == "5.1"

    playlist = root / "audio" / "eng-0" / "index.m3u8"
    playlist.write_text("#EXTM3U\n#EXTINF:4.0,\nsegment_00000.m4s\n#EXT-X-ENDLIST\n", encoding="utf-8")
    (playlist.parent / "segment_00000.m4s").write_bytes(b"segment")
    manager._write_master(root, plan, ["eng-0"], [])

    master = (root / "master.m3u8").read_text(encoding="utf-8")
    assert 'CHANNELS="6"' in master
    assert 'CHANNELS="7"' not in master


def test_aac_5_1_side_is_normalized_instead_of_copied(tmp_path) -> None:
    manager = HlsManager(DummySettings(tmp_path / "hls"))  # type: ignore[arg-type]
    probe = {
        "format": {"duration": "120", "format_name": "matroska"},
        "streams": [
            {
                "index": 1,
                "codec_type": "audio",
                "codec_name": "aac",
                "profile": "LC",
                "sample_rate": "48000",
                "channels": 6,
                "channel_layout": "5.1(side)",
                "tags": {"language": "eng"},
                "disposition": {"default": 1},
            }
        ],
    }

    audio = manager.build_plan(Path("/media/movie.mkv"), probe)["hls"]["audio"][0]

    assert audio["action"] == "transcode"
    assert audio["output_channels"] == 6
    assert "browser-safe 5.1 normalization" in audio["reason"]


def test_processing_plan_ignores_attached_cover_art_video_stream(tmp_path) -> None:
    manager = HlsManager(DummySettings(tmp_path))  # type: ignore[arg-type]
    probe = {
        "format": {"duration": "120", "format_name": "flac"},
        "streams": [
            {
                "index": 0,
                "codec_type": "audio",
                "codec_name": "flac",
                "sample_rate": "48000",
                "channels": 2,
            },
            {
                "index": 1,
                "codec_type": "video",
                "codec_name": "mjpeg",
                "width": 600,
                "height": 600,
                "disposition": {"attached_pic": 1},
            },
        ],
    }

    plan = manager.build_plan(Path("/media/album.flac"), probe)

    assert plan["hls"]["video"] is None
    assert len(plan["hls"]["audio"]) == 1
    assert plan["hls"]["audio"][0]["source_index"] == 0


def test_processing_plan_transcodes_unsafe_video_and_records_image_subtitle_warning(tmp_path) -> None:
    manager = HlsManager(DummySettings(tmp_path))  # type: ignore[arg-type]
    probe = {
        "format": {"duration": "90"},
        "streams": [
            {
                "index": 0,
                "codec_type": "video",
                "codec_name": "h264",
                "pix_fmt": "yuv420p10le",
                "profile": "High 10",
                "bits_per_raw_sample": "10",
                "field_order": "progressive",
            },
            {
                "index": 1,
                "codec_type": "subtitle",
                "codec_name": "hdmv_pgs_subtitle",
                "tags": {"language": "jpn"},
                "disposition": {"forced": 1},
            },
        ],
    }

    plan = manager.build_plan(Path("/media/high10.mkv"), probe)

    assert plan["hls"]["video"]["action"] == "transcode"
    subtitle = plan["hls"]["subtitles"][0]
    assert subtitle["kind"] == "image"
    assert subtitle["forced"] is True
    assert subtitle["action"] == "unsupported"
    assert any("Forced" in warning and "OCR or burn-in" in warning for warning in plan["warnings"])


def test_processing_plan_reports_non_h264_level_and_styled_subtitle_accurately(tmp_path) -> None:
    manager = HlsManager(DummySettings(tmp_path))  # type: ignore[arg-type]
    probe = {
        "format": {"duration": "90"},
        "streams": [
            {
                "index": 0,
                "codec_type": "video",
                "codec_name": "hevc",
                "pix_fmt": "yuv420p10le",
                "profile": "Main 10",
                "level": 120,
                "field_order": "progressive",
            },
            {
                "index": 1,
                "codec_type": "subtitle",
                "codec_name": "ass",
                "tags": {"language": "pol"},
            },
        ],
    }

    plan = manager.build_plan(Path("/media/hevc-styled.mkv"), probe)

    reasons = plan["hls"]["video"]["reasons"]
    assert any("hevc video requires" in reason for reason in reasons)
    assert not any("H.264 level" in reason for reason in reasons)
    assert any("advanced positioning and styling may be lost" in warning for warning in plan["warnings"])


def test_package_honors_background_yield_before_starting_ffmpeg(tmp_path) -> None:
    source = make_source(tmp_path / "yielded.mkv", duration=3, audio_codecs=("aac",))
    manager = HlsManager(DummySettings(tmp_path / "hls"))  # type: ignore[arg-type]
    manager.request_cancel(77)

    with pytest.raises(RuntimeError, match="yielded to an on-demand playback request"):
        manager.package(77, source)

    assert not manager.processes
    assert not (tmp_path / "hls" / "77" / "current.json").exists()
    manager.clear_cancel(77)


def test_package_builds_shared_video_alternate_audio_master_and_atomic_version(tmp_path) -> None:
    source = make_source(tmp_path / "multi-audio.mkv")
    manager = HlsManager(DummySettings(tmp_path / "hls"))  # type: ignore[arg-type]

    result = manager.package(7, source)

    assert result["status"] == "ready"
    assert result["mode"] == "remux"
    assert manager.current_version(7) == result["version"]
    root = manager.published_root(7)
    assert root is not None
    assert not list((tmp_path / "hls" / ".processing").glob("7-*"))
    master = (root / "master.m3u8").read_text(encoding="utf-8")
    assert master.count("#EXT-X-MEDIA:TYPE=AUDIO") == 2
    assert 'LANGUAGE="eng"' in master
    assert 'LANGUAGE="pol"' in master
    assert master.count("video/source/index.m3u8") == 1
    assert 'AUDIO="audio"' in master
    assert (root / "video" / "source" / "index.m3u8").exists()
    audio_playlists = sorted((root / "audio").glob("*/index.m3u8"))
    assert len(audio_playlists) == 2
    assert all(probe_codecs(playlist) == ["aac"] for playlist in audio_playlists)
    assert probe_codecs(root / "video" / "source" / "index.m3u8") == ["h264"]
    assert manager.validate_package(root)["playlists"] == 4
    assert not (root / ".thumbnail-input.mp4").exists()
    thumbnail = root / "thumbnail.jpg"
    assert manager.thumbnail_path(7) == thumbnail
    assert probe_codecs(thumbnail) == ["mjpeg"]
    dimensions = json.loads(run([
        "ffprobe", "-v", "error", "-show_entries", "stream=width,height",
        "-of", "json", str(thumbnail),
    ]).stdout)["streams"][0]
    assert dimensions["width"] == 480
    assert dimensions["height"] > 0


def test_copied_main_profile_video_declares_exact_avc_decoder_configuration(tmp_path: Path) -> None:
    source = make_source(
        tmp_path / "main-eac3.mkv",
        duration=5,
        profile="main",
        gop=48,
        audio_codecs=("eac3",),
        audio_channel_layout="5.1(side)",
    )
    manager = HlsManager(DummySettings(tmp_path / "hls"))  # type: ignore[arg-type]

    result = manager.package(17, source)

    assert result["plan"]["hls"]["video"]["action"] == "copy"
    assert result["plan"]["hls"]["audio"][0]["action"] == "transcode"
    root = manager.published_root(17)
    assert root is not None
    expected_codec = avc_codec_from_init(root / "video" / "source" / "init.mp4")
    master = root / "master.m3u8"
    assert f'CODECS="{expected_codec},mp4a.40.2"' in master.read_text(encoding="utf-8")
    package_metadata = json.loads((root / "package.json").read_text(encoding="utf-8"))
    assert package_metadata["package_format_version"] == 3
    assert manager.package_ready(17) is True

    (root / "package.json").write_text(
        json.dumps({**package_metadata, "package_format_version": 2}),
        encoding="utf-8",
    )
    assert manager.package_ready(17) is True
    (root / "package.json").write_text(json.dumps(package_metadata), encoding="utf-8")

    audio_init = next((root / "audio").glob("*/init.mp4"))
    audio_stream = json.loads(
        run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "stream=channels,channel_layout,extradata_size",
                "-of",
                "json",
                str(audio_init),
            ]
        ).stdout
    )["streams"][0]
    assert audio_stream["channels"] == 6
    assert audio_stream["channel_layout"] == "5.1"
    assert audio_stream["extradata_size"] < 10

    wrong_codec = "avc1.4d0028" if expected_codec != "avc1.4d0028" else "avc1.4d4028"
    master.write_text(
        master.read_text(encoding="utf-8").replace(expected_codec, wrong_codec),
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="wrong H.264 codec"):
        manager.validate_package(root, probe_streams=False)
    assert manager.package_ready(17) is False


def test_package_ready_rejects_legacy_aac_5_1_program_config_element(tmp_path: Path) -> None:
    source = make_source(
        tmp_path / "side-layout.mkv",
        duration=2,
        audio_codecs=("eac3",),
        audio_channel_layout="5.1(side)",
    )
    manager = HlsManager(DummySettings(tmp_path / "hls"))  # type: ignore[arg-type]
    manager.package(18, source)
    root = manager.published_root(18)
    assert root is not None
    audio_dir = next((root / "audio").iterdir())

    run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-y",
            "-i",
            str(source),
            "-map",
            "0:1",
            "-vn",
            "-sn",
            "-c:a",
            "aac",
            "-profile:a",
            "aac_low",
            "-b:a",
            "512k",
            "-ar",
            "48000",
            *manager._hls_output_args(audio_dir),
        ]
    )

    with pytest.raises(RuntimeError, match="Chromium rejects"):
        manager.validate_package(root, probe_streams=False)
    assert manager.package_ready(18) is False


def test_package_transcodes_high10_video_and_ac3_audio_to_h264_aac(tmp_path) -> None:
    source = make_source(
        tmp_path / "unsafe.mkv",
        duration=5,
        pixel_format="yuv420p10le",
        profile="high10",
        gop=96,
        audio_codecs=("ac3",),
    )
    manager = HlsManager(DummySettings(tmp_path / "hls"))  # type: ignore[arg-type]

    result = manager.package(8, source)

    assert result["mode"] == "transcode"
    assert result["plan"]["hls"]["video"]["action"] == "transcode"
    assert result["plan"]["hls"]["audio"][0]["action"] == "transcode"
    root = manager.published_root(8)
    assert root is not None
    video = combined_first_segment(root / "video" / "source" / "index.m3u8")
    audio = combined_first_segment(next((root / "audio").glob("*/index.m3u8")))
    assert probe_codecs(video) == ["h264"]
    assert probe_codecs(audio) == ["aac"]


def test_sparse_source_keyframes_trigger_video_transcode_for_four_second_segments(tmp_path) -> None:
    source = make_source(tmp_path / "sparse.mkv", duration=22, gop=240, audio_codecs=("aac",))
    manager = HlsManager(DummySettings(tmp_path / "hls"))  # type: ignore[arg-type]

    plan = manager.build_plan(source)

    assert plan["hls"]["segment_duration_seconds"] == HLS_SEGMENT_SECONDS
    assert plan["hls"]["video"]["action"] == "transcode"
    assert any("keyframes" in reason for reason in plan["hls"]["video"]["reasons"])


def test_text_sidecar_is_normalized_and_declared_in_master_playlist(tmp_path) -> None:
    source = make_source(tmp_path / "subtitled.mkv", duration=5, audio_codecs=("aac",))
    subtitle = tmp_path / "movie.pl.srt"
    subtitle.write_text("1\n00:00:00,500 --> 00:00:02,000\nDzień dobry\n", encoding="utf-8")
    manager = HlsManager(DummySettings(tmp_path / "hls"))  # type: ignore[arg-type]

    result = manager.package(
        9,
        source,
        subtitle_sources=[{"path": str(subtitle), "language": "pol", "label": "Polish"}],
    )

    root = manager.published_root(9)
    assert root is not None
    master = (root / "master.m3u8").read_text(encoding="utf-8")
    assert "#EXT-X-MEDIA:TYPE=SUBTITLES" in master
    assert 'LANGUAGE="pol"' in master
    assert 'SUBTITLES="subs"' in master
    vtt = next((root / "subtitles").glob("*/subtitle.vtt"))
    assert "WEBVTT" in vtt.read_text(encoding="utf-8")
    assert "Dzień dobry" in vtt.read_text(encoding="utf-8")


def test_mojibake_bom_srt_sidecar_is_forced_through_subrip_demuxer(tmp_path) -> None:
    source = make_source(tmp_path / "mojibake-subtitled.mkv", duration=3, audio_codecs=("aac",))
    subtitle = tmp_path / "movie.en.srt"
    expected = "1\n00:00:00,500 --> 00:00:02,000\nTekst, który odzyskano\n"
    mojibake = ("\ufeff" + expected).encode("utf-8").decode("cp1250")
    assert mojibake.startswith("ď»ż1")
    assert "ktĂłry" in mojibake
    subtitle.write_text(mojibake, encoding="utf-8")
    original = subtitle.read_bytes()
    manager = HlsManager(DummySettings(tmp_path / "hls"))  # type: ignore[arg-type]

    manager.package(
        14,
        source,
        subtitle_sources=[{"path": str(subtitle), "language": "eng", "label": "English"}],
    )

    root = manager.published_root(14)
    assert root is not None
    vtt = next((root / "subtitles").glob("*/subtitle.vtt"))
    rendered = vtt.read_text(encoding="utf-8")
    assert "Tekst, który odzyskano" in rendered
    assert "ktĂłry" not in rendered
    assert subtitle.read_bytes() == original
    assert not list(root.glob(".normalized-subtitle-*.srt"))


def test_mojibake_srt_uses_staged_input_and_removes_it_after_ffmpeg(tmp_path, monkeypatch) -> None:
    sidecar = tmp_path / "movie.pl.srt"
    expected = "1\n00:00:00,000 --> 00:00:01,000\nZażółć gęślą jaźń\n"
    mojibake = ("\ufeff" + expected).encode("utf-8").decode("cp1250")
    sidecar.write_text(mojibake, encoding="utf-8")
    original = sidecar.read_bytes()
    stage = tmp_path / "stage"
    stage.mkdir()
    manager = HlsManager(DummySettings(tmp_path / "hls"))  # type: ignore[arg-type]
    inputs: list[Path] = []

    def capture_input(_media_id, command, _log):
        input_path = Path(command[command.index("-i") + 1])
        inputs.append(input_path)
        assert input_path.parent == stage
        assert input_path != sidecar
        assert input_path.read_text(encoding="utf-8") == expected

    monkeypatch.setattr(manager, "_run_ffmpeg", capture_input)
    plan = {"index": 0, "path": str(sidecar), "codec": "srt", "language": "pol", "sidecar": True}

    manager._package_subtitle(1, tmp_path / "source.mkv", stage, plan, 1.0)

    assert len(inputs) == 1
    assert not inputs[0].exists()
    assert sidecar.read_bytes() == original


def test_mojibake_srt_removes_staged_input_when_ffmpeg_fails(tmp_path, monkeypatch) -> None:
    sidecar = tmp_path / "movie.pl.srt"
    expected = "1\n00:00:00,000 --> 00:00:01,000\nKtóry napis\n"
    sidecar.write_text(("\ufeff" + expected).encode("utf-8").decode("cp1250"), encoding="utf-8")
    stage = tmp_path / "stage"
    stage.mkdir()
    manager = HlsManager(DummySettings(tmp_path / "hls"))  # type: ignore[arg-type]
    inputs: list[Path] = []

    def fail_ffmpeg(_media_id, command, _log):
        inputs.append(Path(command[command.index("-i") + 1]))
        assert inputs[0].is_file()
        raise RuntimeError("simulated FFmpeg failure")

    monkeypatch.setattr(manager, "_run_ffmpeg", fail_ffmpeg)
    plan = {"index": 0, "path": str(sidecar), "codec": "srt", "language": "pol", "sidecar": True}

    with pytest.raises(RuntimeError, match="simulated FFmpeg failure"):
        manager._package_subtitle(1, tmp_path / "source.mkv", stage, plan, 1.0)

    assert len(inputs) == 1
    assert not inputs[0].exists()


def test_mojibake_srt_removes_staged_input_when_cancelled(tmp_path, monkeypatch) -> None:
    sidecar = tmp_path / "movie.pl.srt"
    expected = "1\n00:00:00,000 --> 00:00:01,000\nKtóry napis\n"
    sidecar.write_text(("\ufeff" + expected).encode("utf-8").decode("cp1250"), encoding="utf-8")
    stage = tmp_path / "stage"
    stage.mkdir()
    manager = HlsManager(DummySettings(tmp_path / "hls"))  # type: ignore[arg-type]
    normalize = manager._normalized_mojibake_srt_input
    inputs: list[Path] = []

    def normalize_then_cancel(source, root):
        normalized = normalize(source, root)
        assert normalized is not None
        inputs.append(normalized)
        manager.request_cancel(1)
        return normalized

    monkeypatch.setattr(manager, "_normalized_mojibake_srt_input", normalize_then_cancel)
    plan = {"index": 0, "path": str(sidecar), "codec": "srt", "language": "pol", "sidecar": True}

    with pytest.raises(RuntimeError, match="yielded to an on-demand playback request"):
        manager._package_subtitle(1, tmp_path / "source.mkv", stage, plan, 1.0)

    assert len(inputs) == 1
    assert not inputs[0].exists()
    assert not manager.processes
    manager.clear_cancel(1)


def test_normal_srt_sidecar_keeps_original_input_path(tmp_path, monkeypatch) -> None:
    sidecar = tmp_path / "movie.en.srt"
    sidecar.write_text("\ufeff1\n00:00:00,000 --> 00:00:01,000\nNormal subtitle\n", encoding="utf-8")
    manager = HlsManager(DummySettings(tmp_path / "hls"))  # type: ignore[arg-type]
    commands: list[list[str]] = []
    monkeypatch.setattr(manager, "_run_ffmpeg", lambda _media_id, command, _log: commands.append(command))
    plan = {"index": 0, "path": str(sidecar), "codec": "srt", "language": "eng", "sidecar": True}

    manager._package_subtitle(1, tmp_path / "source.mkv", tmp_path / "stage", plan, 1.0)

    assert Path(commands[0][commands[0].index("-i") + 1]) == sidecar


def test_cp1250_srt_uses_temporary_utf8_input(tmp_path, monkeypatch) -> None:
    sidecar = tmp_path / "movie.pl.srt"
    expected = "1\n00:00:00,000 --> 00:00:01,000\nNasze Słońce umiera.\n"
    sidecar.write_bytes(expected.encode("cp1250"))
    original = sidecar.read_bytes()
    stage = tmp_path / "stage"
    stage.mkdir()
    manager = HlsManager(DummySettings(tmp_path / "hls"))  # type: ignore[arg-type]
    inputs: list[Path] = []

    def capture_input(_media_id, command, _log):
        input_path = Path(command[command.index("-i") + 1])
        inputs.append(input_path)
        assert input_path != sidecar
        assert input_path.read_text(encoding="utf-8") == expected

    monkeypatch.setattr(manager, "_run_ffmpeg", capture_input)
    plan = {"index": 0, "path": str(sidecar), "codec": "srt", "language": "pol", "sidecar": True}

    manager._package_subtitle(1, tmp_path / "source.mkv", stage, plan, 1.0)

    assert len(inputs) == 1
    assert not inputs[0].exists()
    assert sidecar.read_bytes() == original


def test_irreversible_mojibake_srt_signature_fails_without_running_ffmpeg(tmp_path, monkeypatch) -> None:
    sidecar = tmp_path / "invalid.en.srt"
    sidecar.write_text("ď»ż1\n😀\n", encoding="utf-8")
    manager = HlsManager(DummySettings(tmp_path / "hls"))  # type: ignore[arg-type]
    calls: list[list[str]] = []
    monkeypatch.setattr(manager, "_run_ffmpeg", lambda _media_id, command, _log: calls.append(command))
    plan = {"index": 0, "path": str(sidecar), "codec": "srt", "language": "eng", "sidecar": True}

    with pytest.raises(RuntimeError, match="malformed UTF-8 BOM signature but could not be normalized"):
        manager._package_subtitle(1, tmp_path / "source.mkv", tmp_path / "stage", plan, 1.0)

    assert calls == []
    assert sidecar.read_text(encoding="utf-8") == "ď»ż1\n😀\n"
    assert not list((tmp_path / "stage").glob(".normalized-subtitle-*.srt"))


@pytest.mark.parametrize(
    ("codec", "demuxer"),
    [("srt", "srt"), ("ass", "ass"), ("ssa", "ass"), ("webvtt", "webvtt")],
)
def test_sidecar_subtitle_command_forces_validated_demuxer(tmp_path, monkeypatch, codec, demuxer) -> None:
    manager = HlsManager(DummySettings(tmp_path / "hls"))  # type: ignore[arg-type]
    commands: list[list[str]] = []
    monkeypatch.setattr(manager, "_run_ffmpeg", lambda _media_id, command, _log: commands.append(command))
    plan = {
        "index": 0,
        "path": str(tmp_path / "extensionless-alias"),
        "codec": codec,
        "language": "eng",
        "sidecar": True,
    }

    manager._package_subtitle(1, tmp_path / "source.mkv", tmp_path / "stage", plan, 1.0)

    assert commands[0][4:8] == ["-f", demuxer, "-i", str(tmp_path / "extensionless-alias")]


def test_embedded_subtitle_command_does_not_force_sidecar_demuxer(tmp_path, monkeypatch) -> None:
    manager = HlsManager(DummySettings(tmp_path / "hls"))  # type: ignore[arg-type]
    commands: list[list[str]] = []
    monkeypatch.setattr(manager, "_run_ffmpeg", lambda _media_id, command, _log: commands.append(command))
    plan = {"index": 0, "source_index": 2, "codec": "srt", "language": "eng"}

    manager._package_subtitle(1, tmp_path / "source.mkv", tmp_path / "stage", plan, 1.0)

    assert commands[0][4:6] == ["-i", str(tmp_path / "source.mkv")]
    assert commands[0][6:8] == ["-map", "0:2"]


def test_audio_only_source_is_fragmented_as_hls(tmp_path) -> None:
    require_ffmpeg()
    source = tmp_path / "music.flac"
    run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=48000:duration=5",
            "-c:a",
            "flac",
            str(source),
        ]
    )
    manager = HlsManager(DummySettings(tmp_path / "hls"))  # type: ignore[arg-type]

    result = manager.package(10, source)

    root = manager.published_root(10)
    assert root is not None
    assert result["status"] == "ready"
    assert result["plan"]["hls"]["video"] is None
    assert manager.thumbnail_path(10) is None
    assert probe_codecs(next((root / "audio").glob("*/index.m3u8"))) == ["aac"]
    assert "video/source" not in (root / "master.m3u8").read_text(encoding="utf-8")


def test_flac_with_attached_cover_is_packaged_as_audio_only_hls(tmp_path) -> None:
    require_ffmpeg()
    audio_source = tmp_path / "music.flac"
    cover = tmp_path / "cover.jpg"
    source = tmp_path / "music-with-cover.flac"
    run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=48000:duration=5",
            "-c:a",
            "flac",
            str(audio_source),
        ]
    )
    run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=blue:s=32x32",
            "-frames:v",
            "1",
            str(cover),
        ]
    )
    run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(audio_source),
            "-i",
            str(cover),
            "-map",
            "0:a:0",
            "-map",
            "1:v:0",
            "-c",
            "copy",
            "-disposition:v:0",
            "attached_pic",
            str(source),
        ]
    )
    source_probe = json.loads(
        run(["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(source)]).stdout
    )
    assert any(
        stream.get("codec_type") == "video" and stream.get("disposition", {}).get("attached_pic") == 1
        for stream in source_probe["streams"]
    )
    manager = HlsManager(DummySettings(tmp_path / "hls"))  # type: ignore[arg-type]

    result = manager.package(12, source)

    root = manager.published_root(12)
    assert root is not None
    assert result["status"] == "ready"
    assert result["plan"]["hls"]["video"] is None
    assert not (root / "video").exists()
    master = (root / "master.m3u8").read_text(encoding="utf-8")
    assert "video/source" not in master
    assert master.count("#EXT-X-STREAM-INF:") == 1
    assert "audio/und-0/index.m3u8" in master
    assert manager.validate_package(root)["playlists"] == 2


def test_validation_rejects_missing_segment(tmp_path) -> None:
    source = make_source(tmp_path / "source.mkv", duration=5, audio_codecs=("aac",))
    manager = HlsManager(DummySettings(tmp_path / "hls"))  # type: ignore[arg-type]
    manager.package(11, source)
    root = manager.published_root(11)
    assert root is not None
    segment = next((root / "video" / "source").glob("segment_*.m4s"))
    segment.unlink()

    with pytest.raises(RuntimeError, match="missing or empty asset"):
        manager.validate_package(root, probe_streams=False)


def test_validation_rejects_audio_renditions_above_5_1(tmp_path) -> None:
    source = make_source(tmp_path / "source.mkv", duration=5, audio_codecs=("aac",))
    manager = HlsManager(DummySettings(tmp_path / "hls"))  # type: ignore[arg-type]
    manager.package(15, source)
    root = manager.published_root(15)
    assert root is not None
    master = root / "master.m3u8"
    text = master.read_text(encoding="utf-8")
    master.write_text(re.sub(r'CHANNELS="\d+"', 'CHANNELS="7"', text, count=1), encoding="utf-8")

    with pytest.raises(RuntimeError, match="supports at most 5.1"):
        manager.validate_package(root, probe_streams=False)


def test_validation_rejects_zero_target_duration(tmp_path) -> None:
    source = make_source(tmp_path / "source.mkv", duration=5, audio_codecs=("aac",))
    manager = HlsManager(DummySettings(tmp_path / "hls"))  # type: ignore[arg-type]
    manager.package(13, source)
    root = manager.published_root(13)
    assert root is not None
    playlist = root / "video" / "source" / "index.m3u8"
    text = playlist.read_text(encoding="utf-8")
    playlist.write_text(
        re.sub(r"#EXT-X-TARGETDURATION:\d+", "#EXT-X-TARGETDURATION:0", text),
        encoding="utf-8",
    )

    with pytest.raises(RuntimeError, match="invalid target duration"):
        manager.validate_package(root, probe_streams=False)


def test_validation_resolves_shared_segment_parents_once_and_rejects_escapes(tmp_path, monkeypatch):
    root = tmp_path / "package"
    video = root / "video"
    video.mkdir(parents=True)
    (root / "master.m3u8").write_text("#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=100\nvideo/index.m3u8\n")
    segments = [f"segment_{index:05}.m4s" for index in range(100)]
    playlist = video / "index.m3u8"
    prefix = "#EXTM3U\n#EXT-X-PLAYLIST-TYPE:VOD\n#EXT-X-TARGETDURATION:4\n"
    playlist.write_text(prefix + "\n".join(segments) + "\n#EXT-X-ENDLIST\n")
    for name in segments:
        (video / name).write_bytes(b"segment")
    manager = HlsManager(DummySettings(tmp_path / "hls"))
    original = Path.resolve
    calls = []

    def resolve(path, *args, **kwargs):
        calls.append(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolve)
    assert manager.validate_package(root, probe_streams=False)["playlists"] == 2
    assert len(calls) <= 5, "Each segment must not trigger a complete network path walk"

    outside = tmp_path / "outside.m4s"
    outside.write_bytes(b"outside")
    playlist.write_text(prefix + "../../outside.m4s\n#EXT-X-ENDLIST\n")
    with pytest.raises(RuntimeError, match="escapes its package root"):
        manager.validate_package(root, probe_streams=False)

    playlist.write_text(prefix + "linked.m4s\n#EXT-X-ENDLIST\n")
    (video / "linked.m4s").symlink_to(outside)
    with pytest.raises(RuntimeError, match="escapes its package root"):
        manager.validate_package(root, probe_streams=False)

    (video / "linked.m4s").unlink()
    (video / "linked.m4s").symlink_to(video / segments[0])
    assert manager.validate_package(root, probe_streams=False)["playlists"] == 2


def test_zero_mode_download_and_sidecar_are_packaged_with_cached_probe_and_plan(tmp_path):
    downloads = tmp_path / 'downloads'
    downloads.mkdir()
    source = make_source(downloads / 'source.mkv', duration=3, audio_codecs=('aac',))
    subtitle = downloads / 'source.en.srt'
    subtitle.write_text('1\n00:00:00,000 --> 00:00:02,000\nRecovered subtitle\n')
    settings = DummySettings(tmp_path / 'hls')
    settings.downloads_dir = downloads
    settings.repair_download_permissions = True
    manager = HlsManager(settings)
    probe = manager.probe_source(source)
    plan = manager.build_plan(source, probe, subtitle_sources=[{'path': str(subtitle), 'language': 'eng'}])
    source.chmod(0)
    subtitle.chmod(0)

    result = manager.package(19, source, probe=probe, plan=plan)

    assert result['status'] == 'ready'
    assert source.stat().st_mode & 0o777 == 0o400
    assert subtitle.stat().st_mode & 0o777 == 0o400
    root = manager.published_root(19)
    assert manager.validate_package(root)['playlists'] == 4
    assert 'Recovered subtitle' in next((root / 'subtitles').glob('*/subtitle.vtt')).read_text()


def test_keyframe_probe_recovers_zero_mode_source_before_planning(tmp_path):
    source = make_source(tmp_path / 'source.mkv', duration=3, audio_codecs=('aac',))
    settings = DummySettings(tmp_path / 'hls')
    settings.downloads_dir = tmp_path
    settings.repair_download_permissions = True
    manager = HlsManager(settings)
    probe = manager.probe_source(source)
    source.chmod(0)

    plan = manager.build_plan(source, probe)

    assert source.stat().st_mode & 0o777 == 0o400
    assert plan['hls']['video']['action'] == 'copy'


def test_cached_package_does_not_regenerate_thumbnail(tmp_path, monkeypatch) -> None:
    source = make_source(tmp_path / "cached.mkv", duration=3, audio_codecs=("aac",))
    manager = HlsManager(DummySettings(tmp_path / "hls"))
    result = manager.package(71, source)
    thumbnail = manager.thumbnail_path(71)
    assert thumbnail and thumbnail.is_file()
    before = thumbnail.stat().st_mtime_ns

    def unexpected_ffmpeg(*args, **kwargs):
        raise AssertionError("Cached conversion must not run FFmpeg")

    monkeypatch.setattr(manager, "_run_ffmpeg", unexpected_ffmpeg)
    cached = manager.package(71, source, plan=result["plan"], probe={"cached": True})
    assert cached["mode"] == "cached"
    assert cached["version"] == result["version"]
    assert thumbnail.stat().st_mtime_ns == before


@pytest.mark.parametrize("generate_art", [True, False])
def test_thumbnail_failure_or_disabled_art_does_not_break_playback(tmp_path, monkeypatch, generate_art) -> None:
    source = make_source(tmp_path / "optional-art.mkv", duration=3, audio_codecs=("aac",))
    settings = DummySettings(tmp_path / "hls")
    settings.generate_art = generate_art
    manager = HlsManager(settings)
    run_ffmpeg = manager._run_ffmpeg
    thumbnail_attempts = []

    def fail_thumbnail(media_id, command, log_path, **kwargs):
        if log_path.name == "thumbnail.log":
            thumbnail_attempts.append(command)
            Path(command[-1]).write_bytes(b"partial")
            raise RuntimeError("thumbnail decoder failed")
        return run_ffmpeg(media_id, command, log_path, **kwargs)

    monkeypatch.setattr(manager, "_run_ffmpeg", fail_thumbnail)
    result = manager.package(72, source)
    assert result["status"] == "ready"
    assert manager.package_ready(72)
    assert manager.thumbnail_path(72) is None
    assert len(thumbnail_attempts) == int(generate_art)


def test_thumbnail_timeout_kills_and_reaps_ffmpeg(tmp_path, monkeypatch) -> None:
    manager = HlsManager(DummySettings(tmp_path))
    actions = []

    class StuckProcess:
        def wait(self, timeout=None):
            actions.append(("wait", timeout))
            if timeout is not None:
                raise subprocess.TimeoutExpired("ffmpeg", timeout)
            return -9

        def kill(self):
            actions.append(("kill", None))

    monkeypatch.setattr("hometv.transcode.subprocess.Popen", lambda *args, **kwargs: StuckProcess())
    with pytest.raises(RuntimeError, match="timed out"):
        manager._run_ffmpeg(7, ["ffmpeg"], tmp_path / "thumbnail.log", timeout=25)
    assert actions == [("wait", 25), ("kill", None), ("wait", None)]
    assert not manager.processes
