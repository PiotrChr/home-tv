"""Persistent SSD handoff. SQLite owns queue state; immutable packages live on SSD.

Only the publisher writes HDD staging. Legacy workers continue to use the original
completion endpoint. A handoff rotates the conversion lease so the encoder can
take another job without retaining ownership of the finished package.
"""
from __future__ import annotations

import json
import secrets
import shutil
import sqlite3
import time
from pathlib import Path

from .conversion_jobs import lease_expiry, lease_token_hash, utcnow
from .worker_protocol import ensure_volume_identity, read_volume_identity

PUBLISHER_ID = "ssd-publisher"
GIB = 1024**3


def staging_dir(settings) -> Path:
    root = settings.publication_staging_root
    if root is None or not root.is_dir() or not read_volume_identity(root):
        raise RuntimeError("SSD publication volume is unavailable or missing its identity")
    return root / ".remote-processing"


def queue_snapshot(conn: sqlite3.Connection) -> dict:
    rows = conn.execute("SELECT media_id, staging_id, original_worker_id, output_bytes, state, attempts, error, queued_at, started_at, completed_at, copy_seconds, publish_seconds FROM publication_queue ORDER BY queued_at").fetchall()
    items = [dict(r) for r in rows]
    reserved = conn.execute("SELECT COALESCE(SUM(reserved_bytes),0),COUNT(*) FROM publication_reservations").fetchone()
    return {"items": items, "reserved_bytes": reserved[0], "reservations": reserved[1],
            "pending_bytes": sum(r["output_bytes"] for r in items if r["state"] != "ready"),
            "pending": sum(r["state"] in ("queued", "publishing") for r in items)}


def admission_status(settings, conn: sqlite3.Connection) -> dict:
    root = staging_dir(settings).parent
    # Reclaim reservations only after the corresponding conversion lease ended.
    conn.execute("DELETE FROM publication_reservations WHERE NOT EXISTS (SELECT 1 FROM playback_conversion_jobs j WHERE j.media_id=publication_reservations.media_id AND j.staging_id=publication_reservations.staging_id AND j.status='running')")
    reserved = int(conn.execute("SELECT COALESCE(SUM(reserved_bytes),0) FROM publication_reservations").fetchone()[0] or 0)
    pending = int(conn.execute("SELECT COALESCE(SUM(output_bytes),0) FROM publication_queue WHERE state!='ready'").fetchone()[0] or 0)
    reserve_bytes = int(settings.publication_reserve_gb) * GIB
    min_free_bytes = int(settings.publication_min_free_gb) * GIB
    max_bytes = int(settings.publication_max_gb) * GIB
    free_bytes = int(shutil.disk_usage(root).free)
    required_free_bytes = min_free_bytes + reserved + reserve_bytes
    projected_budget_bytes = pending + reserved + reserve_bytes
    conn.commit()
    reason = None
    if projected_budget_bytes > max_bytes:
        reason = "publication_queue_budget_full"
    elif free_bytes < required_free_bytes:
        reason = "insufficient_free_space"
    return {
        "available": reason is None,
        "reason": reason,
        "free_bytes": free_bytes,
        "required_free_bytes": required_free_bytes,
        "min_free_bytes": min_free_bytes,
        "reserve_bytes": reserve_bytes,
        "reserved_bytes": reserved,
        "pending_bytes": pending,
        "max_bytes": max_bytes,
        "staging_root": str(root),
    }


def admission_available(settings, conn: sqlite3.Connection) -> bool:
    return bool(admission_status(settings, conn)["available"])


def reserve(settings, conn: sqlite3.Connection, job: dict) -> None:
    conn.execute("INSERT INTO publication_reservations VALUES (?,?,?)",
                 (job["media_id"], job["staging_id"], settings.publication_reserve_gb * GIB))
    conn.commit()


def enqueue(settings, conn: sqlite3.Connection, media_id: int, payload: dict, manager) -> dict:
    existing = conn.execute("SELECT * FROM publication_queue WHERE media_id=?", (media_id,)).fetchone()
    if existing and existing["staging_id"] == payload["staging_id"]:
        if (existing["original_worker_id"] != payload["worker_id"]
                or existing["original_token_hash"] != lease_token_hash(payload["lease_token"])):
            raise ValueError("SSD handoff does not own this conversion")
        return {"status": existing["state"], "staging_id": existing["staging_id"]}
    root = staging_dir(settings) / payload["staging_id"]
    if not conn.execute("SELECT 1 FROM publication_reservations WHERE media_id=? AND staging_id=?",
                        (media_id, payload["staging_id"])).fetchone():
        raise ValueError("Conversion was not admitted to the SSD queue")
    # Reject links before following any package metadata.
    from .worker import _validate_package_root
    _validate_package_root(root)
    metadata = json.loads((root / "package.json").read_text())
    if metadata.get("version") != payload["version"]:
        raise ValueError("SSD package version differs from the conversion")
    manager.validate_package(root)
    output_bytes = sum(p.stat().st_size for p in root.rglob("*") if p.is_file())
    now = utcnow()
    completion = {**payload, "worker_id": PUBLISHER_ID, "lease_token": secrets.token_urlsafe(32)}
    conn.execute("BEGIN IMMEDIATE")
    try:
        cursor = conn.execute("""UPDATE playback_conversion_jobs SET worker_id=?, lease_token_hash=?,
            lease_expires_at=?, finalizing_at=NULL, finalize_expires_at=NULL, progress=?, updated_at=?
            WHERE media_id=? AND status='running' AND worker_kind='remote' AND worker_id=?
              AND lease_token_hash=? AND lease_expires_at>? AND staging_id=? AND cancel_requested=0""",
            (PUBLISHER_ID, lease_token_hash(completion["lease_token"]), lease_expiry(86400),
             json.dumps({"stage": "publish_queued", "detail": "Waiting for HDD publication.", "percent": 98}), now,
             media_id, payload["worker_id"], lease_token_hash(payload["lease_token"]), now, payload["staging_id"]))
        if cursor.rowcount != 1:
            raise ValueError("Conversion lease changed before SSD handoff")
        conn.execute("DELETE FROM publication_queue WHERE media_id=?", (media_id,))
        conn.execute("""INSERT INTO publication_queue
            (media_id,staging_id,original_worker_id,original_token_hash,payload,output_bytes,queued_at)
            VALUES (?,?,?,?,?,?,?)""", (media_id, payload["staging_id"], payload["worker_id"],
                lease_token_hash(payload["lease_token"]), json.dumps(completion), output_bytes, now))
        conn.execute("DELETE FROM publication_reservations WHERE media_id=?", (media_id,))
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return {"status": "queued", "staging_id": payload["staging_id"], "output_bytes": output_bytes}


def next_publication(conn: sqlite3.Connection) -> dict | None:
    now = utcnow()
    conn.execute("BEGIN IMMEDIATE")
    try:
        # Queue ownership survives publisher downtime. These leases are excluded
        # from conversion reaping; a publisher outage never forces a re-encode.
        conn.execute("""UPDATE playback_conversion_jobs SET lease_expires_at=?
            WHERE worker_id=? AND status='running' AND EXISTS (SELECT 1 FROM publication_queue p
            WHERE p.media_id=playback_conversion_jobs.media_id AND p.staging_id=playback_conversion_jobs.staging_id
            AND p.state IN ('queued','publishing'))""", (lease_expiry(86400), PUBLISHER_ID))
        row = conn.execute("""SELECT p.* FROM publication_queue p JOIN playback_conversion_jobs j
            ON j.media_id=p.media_id AND j.staging_id=p.staging_id
            WHERE p.state IN ('queued','publishing') AND p.retry_at<=?
            ORDER BY p.queued_at LIMIT 1""", (time.time(),)).fetchone()
        if row is None:
            conn.commit()
            return None
        job = conn.execute("SELECT * FROM playback_conversion_jobs WHERE media_id=?", (row["media_id"],)).fetchone()
        if job["cancel_requested"] or job["status"] == "error":
            conn.execute("UPDATE publication_queue SET state='cancelled',error='Conversion cancelled; SSD package retained' WHERE media_id=?", (row["media_id"],))
            conn.execute("UPDATE playback_conversion_jobs SET status='error',error='Publication cancelled',lease_expires_at=NULL WHERE media_id=? AND status='running'", (row["media_id"],))
            conn.execute("UPDATE media SET hls_status='pending' WHERE id=? AND hls_status!='ready'", (row["media_id"],))
            conn.commit()
            return None
        # A crash after /complete but before acknowledgement needs cleanup only.
        ready = job["status"] == "ready"
        conn.execute("UPDATE publication_queue SET state='publishing', started_at=COALESCE(started_at,?), attempts=attempts+CASE WHEN state='queued' THEN 1 ELSE 0 END WHERE media_id=?", (now, row["media_id"]))
        if not ready:
            conn.execute("UPDATE playback_conversion_jobs SET progress=?,updated_at=? WHERE media_id=?", (json.dumps({"stage": "publishing", "detail": "Copying SSD package to HDD.", "percent": 98}), now, row["media_id"]))
        conn.commit()
        return {"media_id": row["media_id"], "payload": json.loads(row["payload"]), "already_ready": ready}
    except BaseException:
        conn.rollback()
        raise


def acknowledge(settings, conn: sqlite3.Connection, media_id: int, staging_id: str,
                copy_seconds: float, publish_seconds: float, *, cleanup_done: bool = False) -> dict:
    row = conn.execute("SELECT p.*,j.status AS job_status FROM publication_queue p JOIN playback_conversion_jobs j ON j.media_id=p.media_id AND j.staging_id=p.staging_id WHERE p.media_id=? AND p.staging_id=?", (media_id, staging_id)).fetchone()
    if not row or row["job_status"] != "ready":
        raise ValueError("HDD publication has not completed")
    # Native NAS deletion is authoritative. SMB/NFS directory caches may still
    # report removed children for tens of seconds; never repeat cleanup through
    # the relay after the authenticated publisher confirms native removal.
    if not cleanup_done:
        root = staging_dir(settings) / staging_id
        if root.is_symlink():
            raise ValueError("SSD staging package is a link")
        if root.exists():
            shutil.rmtree(root)
    conn.execute("UPDATE publication_queue SET state='ready',payload='{}',error=NULL,completed_at=COALESCE(completed_at,?),copy_seconds=COALESCE(copy_seconds,?),publish_seconds=COALESCE(publish_seconds,?) WHERE media_id=?", (utcnow(), copy_seconds, publish_seconds, media_id))
    conn.commit()
    return {"status": "ready"}


def retry(conn: sqlite3.Connection, media_id: int, staging_id: str, error: str) -> None:
    conn.execute("UPDATE publication_queue SET state='queued',error=?,retry_at=? WHERE media_id=? AND staging_id=? AND state!='ready'", (error[-2000:], time.time()+30, media_id, staging_id))
    conn.commit()
