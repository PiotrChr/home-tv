#!/usr/bin/env python3
"""Measure sustained HLS throughput with GPU/CPU slots sharing one host."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import platform
import queue
import statistics
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hometv.config import Settings
from hometv.transcode import HlsManager
from hometv.worker import media_tool_version, select_hardware_decode, select_video_encoder


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--hardware-decode", choices=("cpu", "auto", "cuda"), default="auto")
    parser.add_argument("--gpu-slots", type=int, default=1)
    parser.add_argument("--cpu-slots", type=int, default=0)
    parser.add_argument("--gpu-threads", type=int, default=4)
    parser.add_argument("--cpu-threads", type=int, default=2)
    parser.add_argument("--jobs", type=int, default=8)
    parser.add_argument("--iterations", type=int, default=3)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    slots = [("nvenc", args.gpu_threads)] * args.gpu_slots + [("cpu", args.cpu_threads)] * args.cpu_slots
    if not slots or args.jobs < len(slots) or min(args.gpu_slots, args.cpu_slots) < 0 or args.iterations < 1:
        parser.error("Require positive iterations/jobs, at least one slot, and at least one job per slot")
    encoders = {mode: select_video_encoder(mode) for mode, _ in slots}
    decode_modes = {mode: select_hardware_decode(args.hardware_decode, encoder) for mode, encoder in encoders.items()}
    source = args.source.resolve()
    with source.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    rounds = []
    for iteration in range(args.iterations):
        pending = queue.Queue()
        for index in range(args.jobs):
            pending.put(index)
        barrier = threading.Barrier(len(slots))
        with tempfile.TemporaryDirectory(prefix="hometv-pool-benchmark-") as scratch:
            def run_slot(slot, mode, threads):
                manager = HlsManager(Settings(data_dir=Path(scratch) / str(slot), transcode_root=None,
                                               playback_ffmpeg_threads=threads, hls_video_encoder=encoders[mode],
                                               hls_x264_preset="veryfast", hls_x264_crf=20,
                                               hls_nvenc_preset="p4", hls_nvenc_cq=20, hls_nvenc_gpu=0,
                                               hls_hardware_decode=decode_modes[mode]))
                completed = []
                barrier.wait()
                while True:
                    try:
                        index = pending.get_nowait()
                    except queue.Empty:
                        return completed
                    start = time.perf_counter()
                    probe = manager.probe_source(source)
                    plan = manager.build_plan(source, probe)
                    if (plan["hls"].get("video") or {}).get("action") != "transcode":
                        raise RuntimeError("The source must require video transcoding")
                    package = manager.package(index + 1, source, probe=probe, plan=plan)
                    completed.append({"job": index, "slot": slot, "encoder": encoders[mode],
                                      "seconds": time.perf_counter() - start,
                                      "duration_seconds": plan["source"]["duration_seconds"],
                                      "status": package["status"]})
            with ThreadPoolExecutor(max_workers=len(slots)) as executor:
                start = time.perf_counter()
                futures = [executor.submit(run_slot, i, mode, threads) for i, (mode, threads) in enumerate(slots)]
                completed = [job for future in futures for job in future.result()]
                seconds = time.perf_counter() - start
            rounds.append({"seconds": seconds,
                           "aggregate_realtime_speed": sum(job["duration_seconds"] for job in completed) / seconds,
                           "jobs": sorted(completed, key=lambda job: job["job"])})
            print(json.dumps({"round": iteration + 1, "seconds": seconds,
                              "aggregate_realtime_speed": rounds[-1]["aggregate_realtime_speed"],
                              "jobs_per_encoder": {encoder: sum(job["encoder"] == encoder for job in completed)
                                                   for encoder in encoders.values()}}), flush=True)
    report = {"host": platform.node(), "ffmpeg": media_tool_version("ffmpeg"), "source_sha256": digest,
              "gpu_slots": args.gpu_slots, "cpu_slots": args.cpu_slots,
              "gpu_threads": args.gpu_threads, "cpu_threads": args.cpu_threads, "hardware_decode": decode_modes,
              "jobs_per_round": args.jobs, "rounds": rounds,
              "median_seconds": statistics.median(r["seconds"] for r in rounds),
              "median_aggregate_realtime_speed": statistics.median(r["aggregate_realtime_speed"] for r in rounds)}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n")


if __name__ == "__main__":
    main()
