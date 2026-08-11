from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from .worker_protocol import path_is_covered


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def lease_expiry(seconds: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=max(30, int(seconds)))).isoformat()


def lease_token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def job_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    data = {key: row[key] for key in row.keys()}
    raw_progress = data.get("progress")
    if isinstance(raw_progress, str) and raw_progress:
        try:
            data["progress"] = json.loads(raw_progress)
        except json.JSONDecodeError:
            data["progress"] = {}
    elif not isinstance(raw_progress, dict):
        data["progress"] = {}
    data["cancel_requested"] = bool(data.get("cancel_requested"))
    return data


def get_job(conn: sqlite3.Connection, media_id: int) -> dict[str, Any] | None:
    return job_to_dict(
        conn.execute("SELECT * FROM playback_conversion_jobs WHERE media_id = ?", (int(media_id),)).fetchone()
    )


def queue_job(
    conn: sqlite3.Connection,
    media_id: int,
    *,
    priority: int,
    source: str,
) -> bool:
    now = utcnow()
    existing = conn.execute(
        "SELECT status, priority, lease_expires_at FROM playback_conversion_jobs WHERE media_id = ?",
        (int(media_id),),
    ).fetchone()
    if existing and existing["status"] == "running":
        if int(existing["priority"] or 20) > int(priority):
            conn.execute(
                "UPDATE playback_conversion_jobs SET priority = ?, source = ?, updated_at = ? WHERE media_id = ?",
                (int(priority), source, now, int(media_id)),
            )
        return False
    if existing and existing["status"] == "queued" and int(existing["priority"] or 20) <= int(priority):
        return False
    conn.execute(
        """
        INSERT INTO playback_conversion_jobs (
          media_id, status, priority, source, created_at, updated_at
        ) VALUES (?, 'queued', ?, ?, ?, ?)
        ON CONFLICT(media_id) DO UPDATE SET
          status = 'queued',
          priority = excluded.priority,
          source = excluded.source,
          worker_kind = NULL,
          worker_id = NULL,
          lease_token_hash = NULL,
          lease_expires_at = NULL,
          staging_id = NULL,
          finalizing_at = NULL,
          finalize_expires_at = NULL,
          attempts = CASE
            WHEN playback_conversion_jobs.status IN ('ready', 'error') THEN 0
            ELSE playback_conversion_jobs.attempts
          END,
          progress = NULL,
          error = NULL,
          cancel_requested = 0,
          completed_at = NULL,
          started_at = CASE
            WHEN playback_conversion_jobs.status IN ('ready', 'error') THEN NULL
            ELSE playback_conversion_jobs.started_at
          END,
          updated_at = excluded.updated_at
        """,
        (int(media_id), int(priority), source, now, now),
    )
    return True


def requeue_expired_jobs(conn: sqlite3.Connection, *, now: str | None = None) -> list[dict[str, Any]]:
    selected_now = now or utcnow()
    # Serialize the normal select/update path.  The predicates on the UPDATEs
    # are still required: callers may already own a deferred transaction and,
    # more importantly, they make this safe if a lease is completed or renewed
    # after a stale row was observed.
    started_transaction = not conn.in_transaction
    if started_transaction:
        conn.execute("BEGIN IMMEDIATE")
    rows = conn.execute(
        """
        SELECT *
          FROM playback_conversion_jobs
         WHERE status = 'running'
           AND lease_expires_at IS NOT NULL
           AND lease_expires_at <= ?
         ORDER BY priority, created_at, media_id
        """,
        (selected_now,),
    ).fetchall()
    if not rows:
        if started_transaction:
            conn.commit()
        return []
    requeued: list[dict[str, Any]] = []
    for row in rows:
        cursor = conn.execute(
            """
        UPDATE playback_conversion_jobs
           SET status = 'queued',
               worker_kind = NULL,
               worker_id = NULL,
               lease_token_hash = NULL,
               lease_expires_at = NULL,
               staging_id = NULL,
               finalizing_at = NULL,
               finalize_expires_at = NULL,
               progress = NULL,
               error = NULL,
               cancel_requested = 0,
               updated_at = ?
         WHERE media_id = ?
           AND status = 'running'
           AND lease_expires_at IS NOT NULL
           AND lease_expires_at <= ?
           AND lease_expires_at = ?
           AND lease_token_hash IS ?
            """,
            (
                selected_now,
                int(row["media_id"]),
                selected_now,
                row["lease_expires_at"],
                row["lease_token_hash"],
            ),
        )
        if cursor.rowcount == 1:
            requeued.append(job_to_dict(row) or {})
    return requeued


def recover_running_jobs(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT *
          FROM playback_conversion_jobs
         WHERE status = 'running' AND worker_kind = 'local'
         ORDER BY priority, created_at, media_id
        """
    ).fetchall()
    if not rows:
        return []
    now = utcnow()
    conn.execute(
        """
        UPDATE playback_conversion_jobs
           SET status = 'queued',
               worker_kind = NULL,
               worker_id = NULL,
               lease_token_hash = NULL,
               lease_expires_at = NULL,
               staging_id = NULL,
               finalizing_at = NULL,
               finalize_expires_at = NULL,
               progress = NULL,
               error = NULL,
               cancel_requested = 0,
               updated_at = ?
         WHERE status = 'running' AND worker_kind = 'local'
        """,
        (now,),
    )
    return [job_to_dict(row) or {} for row in rows]


def _claim(
    conn: sqlite3.Connection,
    *,
    media_id: int | None,
    worker_kind: str,
    worker_id: str,
    lease_seconds: int,
    eligible_path_prefixes: list[str] | None = None,
) -> dict[str, Any] | None:
    if conn.in_transaction:
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        params: tuple[Any, ...]
        where = "job.status = 'queued' AND media.duplicate_of_id IS NULL"
        params = ()
        if media_id is not None:
            where += " AND job.media_id = ?"
            params = (int(media_id),)
        if eligible_path_prefixes and media_id is None:
            candidates = conn.execute(
                f"""
                SELECT job.*, media.path AS media_path
                  FROM playback_conversion_jobs job
                  JOIN media ON media.id = job.media_id
                 WHERE {where}
                 ORDER BY job.priority, job.created_at, job.media_id
                 LIMIT 500
                """,
                params,
            ).fetchall()
            row = next(
                (
                    candidate
                    for candidate in candidates
                    if path_is_covered(str(candidate["media_path"]), eligible_path_prefixes)
                ),
                None,
            )
        else:
            row = conn.execute(
                f"""
                SELECT job.*
                  FROM playback_conversion_jobs job
                  JOIN media ON media.id = job.media_id
                 WHERE {where}
                 ORDER BY job.priority, job.created_at, job.media_id
                 LIMIT 1
                """,
                params,
            ).fetchone()
        if not row:
            conn.commit()
            return None
        token = secrets.token_urlsafe(32)
        now = utcnow()
        staging_id = secrets.token_hex(20) if worker_kind == "remote" else None
        cursor = conn.execute(
            """
            UPDATE playback_conversion_jobs
               SET status = 'running',
                   worker_kind = ?,
                   worker_id = ?,
                   lease_token_hash = ?,
                   lease_expires_at = ?,
                   staging_id = ?,
                   attempts = attempts + 1,
                   progress = NULL,
                   error = NULL,
                   cancel_requested = 0,
                   started_at = COALESCE(started_at, ?),
                   updated_at = ?
             WHERE media_id = ? AND status = 'queued'
            """,
            (
                worker_kind,
                worker_id,
                lease_token_hash(token),
                lease_expiry(lease_seconds),
                staging_id,
                now,
                now,
                int(row["media_id"]),
            ),
        )
        if cursor.rowcount != 1:
            conn.rollback()
            return None
        claimed = conn.execute(
            "SELECT * FROM playback_conversion_jobs WHERE media_id = ?", (int(row["media_id"]),)
        ).fetchone()
        conn.commit()
        result = job_to_dict(claimed) or {}
        result["lease_token"] = token
        return result
    except Exception:
        conn.rollback()
        raise


def claim_next_job(
    conn: sqlite3.Connection,
    *,
    worker_kind: str,
    worker_id: str,
    lease_seconds: int,
    eligible_path_prefixes: list[str] | None = None,
) -> dict[str, Any] | None:
    return _claim(
        conn,
        media_id=None,
        worker_kind=worker_kind,
        worker_id=worker_id,
        lease_seconds=lease_seconds,
        eligible_path_prefixes=eligible_path_prefixes,
    )


def claim_media_job(
    conn: sqlite3.Connection,
    media_id: int,
    *,
    worker_kind: str,
    worker_id: str,
    lease_seconds: int,
) -> dict[str, Any] | None:
    return _claim(
        conn,
        media_id=int(media_id),
        worker_kind=worker_kind,
        worker_id=worker_id,
        lease_seconds=lease_seconds,
    )


def heartbeat_job(
    conn: sqlite3.Connection,
    media_id: int,
    *,
    worker_id: str,
    lease_token: str,
    lease_seconds: int,
    progress: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    now = utcnow()
    cursor = conn.execute(
        """
        UPDATE playback_conversion_jobs
           SET lease_expires_at = ?,
               progress = ?,
               updated_at = ?
         WHERE media_id = ?
           AND status = 'running'
           AND worker_id = ?
           AND lease_token_hash = ?
           AND lease_expires_at > ?
        """,
        (
            lease_expiry(lease_seconds),
            json.dumps(progress or {}, separators=(",", ":")),
            now,
            int(media_id),
            worker_id,
            lease_token_hash(lease_token),
            now,
        ),
    )
    conn.commit()
    return get_job(conn, media_id) if cursor.rowcount == 1 else None


def begin_finalization_job(
    conn: sqlite3.Connection,
    media_id: int,
    *,
    worker_id: str,
    lease_token: str,
    finalization_seconds: int = 15 * 60,
) -> dict[str, Any] | None:
    now = utcnow()
    expires = lease_expiry(max(300, int(finalization_seconds)))
    cursor = conn.execute(
        """
        UPDATE playback_conversion_jobs
           SET finalizing_at = ?,
               finalize_expires_at = ?,
               lease_expires_at = ?,
               progress = ?,
               updated_at = ?
         WHERE media_id = ?
           AND status = 'running'
           AND worker_kind = 'remote'
           AND worker_id = ?
           AND lease_token_hash = ?
           AND lease_expires_at > ?
        """,
        (
            now,
            expires,
            expires,
            json.dumps({"stage": "validating", "percent": 99.0}, separators=(",", ":")),
            now,
            int(media_id),
            worker_id,
            lease_token_hash(lease_token),
            now,
        ),
    )
    conn.commit()
    return get_job(conn, media_id) if cursor.rowcount == 1 else None


def complete_job(
    conn: sqlite3.Connection,
    media_id: int,
    *,
    worker_id: str,
    lease_token: str,
    progress: dict[str, Any] | None = None,
    commit: bool = True,
) -> bool:
    now = utcnow()
    cursor = conn.execute(
        """
        UPDATE playback_conversion_jobs
           SET status = 'ready',
               lease_token_hash = NULL,
               lease_expires_at = NULL,
               progress = ?,
               error = NULL,
               cancel_requested = 0,
               completed_at = ?,
               finalizing_at = NULL,
               finalize_expires_at = NULL,
               updated_at = ?
         WHERE media_id = ?
           AND status = 'running'
           AND worker_id = ?
           AND lease_token_hash = ?
        """,
        (
            json.dumps(progress or {}, separators=(",", ":")),
            now,
            now,
            int(media_id),
            worker_id,
            lease_token_hash(lease_token),
        ),
    )
    if commit:
        conn.commit()
    return cursor.rowcount == 1


def fail_job(
    conn: sqlite3.Connection,
    media_id: int,
    *,
    worker_id: str,
    lease_token: str,
    error: str,
    retryable: bool,
    max_attempts: int,
) -> str | None:
    row = conn.execute(
        """
        SELECT attempts
          FROM playback_conversion_jobs
         WHERE media_id = ?
           AND status = 'running'
           AND worker_id = ?
           AND lease_token_hash = ?
        """,
        (int(media_id), worker_id, lease_token_hash(lease_token)),
    ).fetchone()
    if not row:
        return None
    status = "queued" if retryable and int(row["attempts"] or 0) < max(1, int(max_attempts)) else "error"
    now = utcnow()
    conn.execute(
        """
        UPDATE playback_conversion_jobs
           SET status = ?,
               worker_kind = CASE WHEN ? = 'queued' THEN NULL ELSE worker_kind END,
               worker_id = CASE WHEN ? = 'queued' THEN NULL ELSE worker_id END,
               lease_token_hash = NULL,
               lease_expires_at = NULL,
               staging_id = CASE WHEN ? = 'queued' THEN NULL ELSE staging_id END,
               progress = NULL,
               error = ?,
               cancel_requested = 0,
               completed_at = CASE WHEN ? = 'error' THEN ? ELSE NULL END,
               finalizing_at = NULL,
               finalize_expires_at = NULL,
               updated_at = ?
         WHERE media_id = ?
        """,
        (status, status, status, status, error[:4000], status, now, now, int(media_id)),
    )
    conn.commit()
    return status


def release_job(
    conn: sqlite3.Connection,
    media_id: int,
    *,
    worker_id: str,
    lease_token: str,
    reason: str,
) -> bool:
    now = utcnow()
    cursor = conn.execute(
        """
        UPDATE playback_conversion_jobs
           SET status = 'queued',
               worker_kind = NULL,
               worker_id = NULL,
               lease_token_hash = NULL,
               lease_expires_at = NULL,
               staging_id = NULL,
               attempts = MAX(0, attempts - 1),
               progress = NULL,
               error = ?,
               cancel_requested = 0,
               finalizing_at = NULL,
               finalize_expires_at = NULL,
               updated_at = ?
         WHERE media_id = ?
           AND status = 'running'
           AND worker_id = ?
           AND lease_token_hash = ?
        """,
        (reason[:4000], now, int(media_id), worker_id, lease_token_hash(lease_token)),
    )
    conn.commit()
    return cursor.rowcount == 1
