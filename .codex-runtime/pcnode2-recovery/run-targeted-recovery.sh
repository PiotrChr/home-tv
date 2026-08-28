#!/usr/bin/env bash

set -euo pipefail

media_id=$1
worker_root=/home/pchrusciel/home-tv-worker
credential=/home/pchrusciel/.config/home-tv/worker-token-current
wrapper_root=/home/pchrusciel/.config/home-tv/recovery-media${media_id}/bin

[[ -x "$wrapper_root/ffmpeg" ]]
[[ -s "$credential" ]]

cd "$worker_root"
export PATH="$wrapper_root:/usr/local/bin:/usr/bin:/bin"
export HOME_TV_REAL_FFMPEG=/usr/bin/ffmpeg

exec .venv/bin/python -c '
import sys
from pathlib import Path
from hometv.worker import main

media_id = sys.argv[1]
token = Path.home().joinpath(".config/home-tv/worker-token-current").read_text(encoding="utf-8").strip()
assert token, "worker credential file is empty"
raise SystemExit(main([
    "--server", "https://hometv.home",
    "--token", token,
    "--worker-id", f"pcnode2-417cc61-media{media_id}-recovery",
    "--concurrency", "1",
    "--once",
    "--insecure",
    "--map", "/data=/mnt/home-tv-fast/home-tv",
    "--map", "/data/movies=/mnt/home-tv-fast/Movies",
    "--map", "/data/tv=/mnt/home-tv-fast/TV",
    "--map", "/data/music=/mnt/home-tv-fast/Music",
    "--map", "/downloads=/mnt/home-tv-bulk1/downloads",
    "--map", "/subtitles=/mnt/home-tv-fast/Subtitles",
    "--publish-root", "/mnt/home-tv-bulk1/home-tv/transcodes",
    "--scratch-root", f"/home/pchrusciel/home-tv-worker-recovery{media_id}-scratch",
]))
' "$media_id"
