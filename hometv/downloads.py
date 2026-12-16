from __future__ import annotations

import re
import sqlite3
import time
import uuid
from pathlib import Path
from urllib.parse import unquote, urlparse

import httpx

from .config import Settings
from .media import utcnow


BLOCKED_SUFFIXES = {".torrent"}


def sanitize_filename(name: str) -> str:
    name = unquote(name).split("/")[-1].strip()
    name = re.sub(r"[^A-Za-z0-9._ -]+", "_", name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    return name or "download.bin"


def validate_direct_url(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError("Only direct HTTP(S) imports are supported")
    if Path(parsed.path).suffix.lower() in BLOCKED_SUFFIXES:
        raise ValueError("Torrent files are not supported")


def target_dir(settings: Settings, target: str) -> Path:
    base = {
        "movies": settings.movies_dir,
        "tv": settings.tv_dir,
        "music": settings.music_dir,
        "downloads": settings.downloads_dir,
    }.get(target, settings.downloads_dir)
    if target != "downloads" and not _is_writable(base):
        return settings.downloads_dir / target
    return base


def _is_writable(path: Path) -> bool:
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / ".home-tv-write-test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def create_download(
    conn: sqlite3.Connection, user_id: int, url: str, target: str, filename: str | None
) -> str:
    validate_direct_url(url)
    parsed = urlparse(url)
    final_name = sanitize_filename(filename or Path(parsed.path).name)
    download_id = str(uuid.uuid4())
    now = utcnow()
    conn.execute(
        """
        INSERT INTO downloads (
          id, user_id, url, target, filename, status, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, 'queued', ?, ?)
        """,
        (download_id, user_id, url, target, final_name, now, now),
    )
    conn.commit()
    return download_id


def run_download(db_path: Path, settings: Settings, download_id: str) -> None:
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM downloads WHERE id = ?", (download_id,)).fetchone()
    if not row:
        conn.close()
        return
    destination_dir = target_dir(settings, row["target"])
    destination_dir.mkdir(parents=True, exist_ok=True)
    destination = destination_dir / sanitize_filename(row["filename"])
    temp_destination = destination.with_suffix(destination.suffix + ".part")
    try:
        _mark(conn, download_id, "running")
        with httpx.stream("GET", row["url"], follow_redirects=True, timeout=60) as response:
            response.raise_for_status()
            total = response.headers.get("content-length")
            total_bytes = int(total) if total and total.isdigit() else None
            if total_bytes and total_bytes > settings.direct_download_limit_bytes:
                raise ValueError("Download exceeds the configured size limit")
            conn.execute(
                "UPDATE downloads SET bytes_total = ?, updated_at = ? WHERE id = ?",
                (total_bytes, utcnow(), download_id),
            )
            conn.commit()
            downloaded = 0
            last_reported_bytes = 0
            last_reported_at = time.monotonic()
            with temp_destination.open("wb") as handle:
                for chunk in response.iter_bytes(chunk_size=1024 * 1024):
                    if not chunk:
                        continue
                    downloaded += len(chunk)
                    if downloaded > settings.direct_download_limit_bytes:
                        raise ValueError("Download exceeds the configured size limit")
                    handle.write(chunk)
                    now_mono = time.monotonic()
                    if downloaded - last_reported_bytes >= 16 * 1024 * 1024 or now_mono - last_reported_at >= 1.0:
                        conn.execute(
                            "UPDATE downloads SET bytes_downloaded = ?, updated_at = ? WHERE id = ?",
                            (downloaded, utcnow(), download_id),
                        )
                        conn.commit()
                        last_reported_bytes = downloaded
                        last_reported_at = now_mono
            if downloaded != last_reported_bytes:
                conn.execute(
                    "UPDATE downloads SET bytes_downloaded = ?, updated_at = ? WHERE id = ?",
                    (downloaded, utcnow(), download_id),
                )
                conn.commit()
        temp_destination.replace(destination)
        conn.execute(
            """
            UPDATE downloads
               SET status = 'complete', output_path = ?, updated_at = ?
             WHERE id = ?
            """,
            (str(destination), utcnow(), download_id),
        )
        conn.commit()
    except Exception as exc:  # noqa: BLE001 - persisted for UI diagnostics.
        temp_destination.unlink(missing_ok=True)
        conn.execute(
            """
            UPDATE downloads
               SET status = 'failed', error = ?, updated_at = ?
             WHERE id = ?
            """,
            (str(exc), utcnow(), download_id),
        )
        conn.commit()
    finally:
        conn.close()


def _mark(conn: sqlite3.Connection, download_id: str, status: str) -> None:
    conn.execute(
        "UPDATE downloads SET status = ?, updated_at = ? WHERE id = ?",
        (status, utcnow(), download_id),
    )
    conn.commit()

