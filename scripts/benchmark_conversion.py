#!/usr/bin/env python3
"""Benchmark the real HLS packager in temporary local scratch, without a server."""
from __future__ import annotations

import argparse
import hashlib
import json
import platform
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hometv.config import Settings
from hometv.transcode import HLS_SAFE_VIDEO_PIXEL_FORMATS, HlsManager
from hometv.worker import media_tool_version, select_hardware_decode, select_video_encoder


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--encoder", choices=("cpu", "nvenc"), required=True)
    parser.add_argument("--hardware-decode", choices=("cpu", "auto", "cuda"), default="cpu")
    parser.add_argument("--threads", type=int, default=4)
    parser.add_argument("--iterations", type=int, default=3)
    parser.add_argument("--scratch-root", type=Path, default=Path(tempfile.gettempdir()))
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.iterations < 1 or args.threads < 1:
        parser.error("iterations and threads must be positive")
    encoder = select_video_encoder(args.encoder)
    hardware_decode = select_hardware_decode(args.hardware_decode, encoder)
    source = args.source.resolve()
    with source.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    runs = []
    for index in range(args.iterations):
        with tempfile.TemporaryDirectory(prefix="hometv-benchmark-", dir=args.scratch_root) as scratch:
            manager = HlsManager(Settings(data_dir=Path(scratch), transcode_root=None,
                                           playback_ffmpeg_threads=args.threads,
                                           hls_video_encoder=encoder,
                                           hls_x264_preset="veryfast", hls_x264_crf=20,
                                           hls_nvenc_preset="p4", hls_nvenc_cq=20, hls_nvenc_gpu=0,
                                           hls_hardware_decode=hardware_decode))
            start = time.perf_counter()
            probe = manager.probe_source(source)
            plan = manager.build_plan(source, probe)
            if (plan["hls"].get("video") or {}).get("action") != "transcode":
                raise RuntimeError("Choose a source that requires video transcoding; remux is not an encoder benchmark")
            stages = {}
            original_run = manager._run_ffmpeg
            def timed_run(media_id, command, log, **kwargs):
                stage = time.perf_counter()
                original_run(media_id, command, log, **kwargs)
                stages[log.stem] = time.perf_counter() - stage
            manager._run_ffmpeg = timed_run
            result = manager.package(index + 1, source, probe=probe, plan=plan)
            elapsed = time.perf_counter() - start
            root = manager.version_dir(index + 1, result["version"])
            # Decode the complete output and count every frame, outside timed work.
            checked = subprocess.run(
                ["ffprobe", "-v", "error", "-threads", "4", "-count_frames", "-select_streams", "v:0",
                 "-show_entries", "stream=codec_name,pix_fmt,width,height,nb_read_frames",
                 "-of", "json", str(root / "video/source/index.m3u8")],
                check=True, capture_output=True, text=True,
            )
            if checked.stderr.strip():
                raise RuntimeError(checked.stderr)
            video = json.loads(checked.stdout)["streams"][0]
            segments = (root / "video/source/index.m3u8").read_text().splitlines()
            segment_lengths = [float(line.split(":")[1].rstrip(",")) for line in segments if line.startswith("#EXTINF:")]
            if video["codec_name"] != "h264" or video["pix_fmt"] not in HLS_SAFE_VIDEO_PIXEL_FORMATS or not segment_lengths:
                raise RuntimeError("Output is not valid browser-safe H.264 HLS")
            if max(segment_lengths) > 4.2:
                raise RuntimeError(f"Unexpected segment duration: {max(segment_lengths)}")
            duration = float(plan["source"]["duration_seconds"])
            runs.append({"seconds": elapsed, "video_seconds": stages["video"],
                         "stages_seconds": stages, "duration_seconds": duration,
                         "realtime_speed": duration / elapsed,
                         "video_fps": int(video["nb_read_frames"]) / stages["video"],
                         "output_bytes": sum(p.stat().st_size for p in root.rglob("*") if p.is_file()),
                         "output_video": video, "max_segment_seconds": max(segment_lengths),
                         "segments": len(segment_lengths)})
            print(json.dumps({"iteration": index + 1, **runs[-1]}), flush=True)
    report = {"host": platform.node(), "encoder": encoder, "threads": args.threads, "hardware_decode": hardware_decode,
              "ffmpeg": media_tool_version("ffmpeg"), "source_sha256": digest,
              "source_bytes": source.stat().st_size,
              "settings": {"x264_preset": "veryfast", "x264_crf": 20, "nvenc_preset": "p4", "nvenc_cq": 20},
              "source_video": {k: plan["hls"]["video"].get(k) for k in ("codec", "pixel_format", "width", "height", "frame_rate")},
              "median_seconds": statistics.median(r["seconds"] for r in runs),
              "median_video_seconds": statistics.median(r["video_seconds"] for r in runs),
              "runs": runs}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n")


if __name__ == "__main__":
    main()
