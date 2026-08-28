#!/usr/bin/env bash

set -euo pipefail

worker_root=/home/pchrusciel/home-tv-worker
credential=/home/pchrusciel/.config/home-tv/worker-token-current

[[ -s "$credential" ]]
cd "$worker_root"

exec .venv/bin/python -c '
import os
from pathlib import Path
from hometv.worker import main

os.setsid()
token = Path.home().joinpath(".config/home-tv/worker-token-current").read_text(encoding="utf-8").strip()
assert token, "worker credential file is empty"
raise SystemExit(main([
    "--server", "https://hometv.home",
    "--token", token,
    "--worker-id", "pcnode2-417cc61-scale1",
    "--concurrency", "1",
    "--insecure",
    "--map", "/data=/mnt/home-tv-fast/home-tv",
    "--map", "/data/movies=/mnt/home-tv-fast/Movies",
    "--map", "/data/tv=/mnt/home-tv-fast/TV",
    "--map", "/data/music=/mnt/home-tv-fast/Music",
    "--map", "/downloads=/mnt/home-tv-bulk1/downloads",
    "--map", "/subtitles=/mnt/home-tv-fast/Subtitles",
    "--publish-root", "/mnt/home-tv-bulk1/home-tv/transcodes",
    "--scratch-root", "/home/pchrusciel/home-tv-worker-scale1-scratch",
]))
'
