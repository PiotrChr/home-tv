from __future__ import annotations

import os
import uuid
from pathlib import Path, PurePosixPath


WORKER_PROTOCOL_VERSION = "1"
VOLUME_SENTINEL = ".home-tv-volume"


def ensure_volume_identity(root: Path) -> str:
    root.mkdir(parents=True, exist_ok=True)
    sentinel = root / VOLUME_SENTINEL
    if sentinel.is_file():
        value = sentinel.read_text(encoding="utf-8").strip()
        if value:
            return value
    value = uuid.uuid4().hex
    temporary = root / f".{VOLUME_SENTINEL}-{uuid.uuid4().hex}.tmp"
    temporary.write_text(value + "\n", encoding="utf-8")
    os.replace(temporary, sentinel)
    return value


def read_volume_identity(root: Path) -> str | None:
    sentinel = root / VOLUME_SENTINEL
    try:
        value = sentinel.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return value or None


def path_is_covered(path: str, prefixes: list[str]) -> bool:
    selected = str(PurePosixPath(path))
    for raw_prefix in prefixes:
        prefix = str(PurePosixPath(raw_prefix))
        if selected == prefix or selected.startswith(prefix.rstrip("/") + "/"):
            return True
    return False
