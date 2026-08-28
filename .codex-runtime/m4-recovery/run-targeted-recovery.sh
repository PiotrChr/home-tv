#!/bin/zsh

set -eu

media_id=$1
worker_root=/Users/piotrchrusciel/home-tv-worker
credential=/Users/piotrchrusciel/.config/home-tv/worker-token-current
wrapper_root=/Users/piotrchrusciel/.config/home-tv/recovery-media${media_id}/bin
scratch_root=/Users/piotrchrusciel/home-tv-worker-recovery${media_id}-scratch

[[ -x "$wrapper_root/ffmpeg" ]]
[[ -s "$credential" ]]

cd "$worker_root"
export PATH="$wrapper_root:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"
export HOME_TV_REAL_FFMPEG=/opt/homebrew/bin/ffmpeg

exec .venv/bin/python -c '
import os
import sys
from pathlib import Path
from hometv.worker import main

media_id = sys.argv[1]
token = Path.home().joinpath(".config/home-tv/worker-token-current").read_text(encoding="utf-8").strip()
assert token, "worker credential file is empty"
os.setsid()
raise SystemExit(main([
    "--server", "https://hometv.home",
    "--token", token,
    "--worker-id", f"m4pro-417cc61-media{media_id}-recovery",
    "--concurrency", "1",
    "--once",
    "--insecure",
    "--publish-root", "/Volumes/bulk1/home-tv/transcodes",
    "--scratch-root", f"/Users/piotrchrusciel/home-tv-worker-recovery{media_id}-scratch",
]))
' "$media_id"
