from __future__ import annotations

import hashlib
import json
import math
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
           AND NOT EXISTS (SELECT 1 FROM publication_queue p
                            WHERE p.media_id = playback_conversion_jobs.media_id
                              AND p.staging_id = playback_conversion_jobs.staging_id
                              AND p.state IN ('queued', 'publishing'))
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


def parse_worker_speed_weights(value: str) -> dict[str, float]:
    weights: dict[str, float] = {}
    for entry in value.split(","):
        if not entry.strip():
            continue
        name, separator, raw = entry.strip().partition("=")
        try:
            weight = float(raw)
        except ValueError as exc:
            raise ValueError("Worker speed weights must use worker_id=positive_number") from exc
        if not separator or not name.strip() or not math.isfinite(weight) or weight <= 0:
            raise ValueError("Worker speed weights must use worker_id=positive_number")
        weights[name.strip()] = weight
    return weights


def _video_work(row: sqlite3.Row) -> bool:
    if row["media_kind"] == "music":
        return False
    try:
        plan = json.loads(row["processing_plan"] or "{}")
        if isinstance(plan, dict) and isinstance(plan.get("hls"), dict):
            video = plan["hls"].get("video")
            return bool(isinstance(video, dict) and video.get("action") == "transcode")
    except (ValueError, TypeError):
        pass
    # An unprobed movie is provisionally treated as video work.
    return True


def _work_cost(row: sqlite3.Row, *, remaining: bool = False) -> float:
    try:
        duration = float(row["duration_seconds"] or 300)
    except (TypeError, ValueError):
        duration = 300.0
    cost = duration if math.isfinite(duration) and duration > 0 else 300.0
    if _video_work(row):
        width, height = row["media_width"], row["media_height"]
        if width and height:
            cost *= max(0.1, min(16.0, float(width) * float(height) / (1920 * 1080)))
    if remaining:
        try:
            progress = json.loads(row["progress"] or "{}")
            percent = float(progress.get("percent", 0))
            if math.isfinite(percent):
                cost *= 1 - max(0, min(99, percent)) / 100
        except (ValueError, TypeError, AttributeError):
            pass
    return max(0.01, cost)


def _scheduled_job(
    conn: sqlite3.Connection,
    *,
    worker_kind: str,
    worker_id: str,
    media_id: int | None,
    path_prefixes: list[str] | None,
    priority_order: str,
    speed_weights: str,
    throughput_limits: str,
    online_seconds: int,
    local_capacity: int,
) -> sqlite3.Row | None:
    """Greedily assign the priority queue to the earliest weighted finish slot.

    Assignments are predictions, not leases. Recompute under BEGIN IMMEDIATE on
    every claim, so busy fast workers can retain backlog without over-claiming.
    """
    order = list(dict.fromkeys(name.strip() for name in priority_order.split(",") if name.strip()))
    weights = parse_worker_speed_weights(speed_weights)
    limits = parse_worker_speed_weights(throughput_limits)
    claimant = "local" if worker_kind == "local" else worker_id
    workers: dict[str, dict[str, Any]] = {}
    if local_capacity > 0 or worker_kind == "local":
        workers["local"] = {"prefixes": ["/"], "slots": [0.0] * max(1, local_capacity)}
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=max(1, online_seconds))).isoformat()
    for row in conn.execute(
        "SELECT worker_id, path_prefixes, concurrency FROM conversion_workers "
        "WHERE last_seen_at >= ? AND status IN ('idle', 'working') "
        "AND NOT EXISTS (SELECT 1 FROM conversion_worker_drains d "
        "WHERE d.worker_id=conversion_workers.worker_id)", (cutoff,),
    ):
        try:
            prefixes = json.loads(row["path_prefixes"])
        except (ValueError, TypeError):
            continue
        if isinstance(prefixes, list) and prefixes and all(isinstance(p, str) for p in prefixes):
            workers[row["worker_id"]] = {"prefixes": prefixes, "slots": [0.0] * max(1, row["concurrency"])}
    # Direct callers may not use registration; the API always registers first.
    workers.setdefault(claimant, {"prefixes": path_prefixes or ["/"], "slots": [0.0]})
    if path_prefixes:
        workers[claimant]["prefixes"] = path_prefixes

    def speed(name: str, row: sqlite3.Row) -> float:
        # GPU video speed is not a multiplier for remux, audio or subtitles.
        return weights.get(name, 1.0) if _video_work(row) else 1.0

    loads = {name: 0.0 for name in workers}
    active_counts: dict[str, int] = {}
    for row in conn.execute(
        """
        SELECT job.*, media.duration_seconds, media.kind AS media_kind, media.processing_plan,
               media.width AS media_width, media.height AS media_height
          FROM playback_conversion_jobs job JOIN media ON media.id = job.media_id
         WHERE job.status = 'running' AND (job.worker_kind = 'local' OR job.lease_expires_at > ?)
         ORDER BY job.media_id
        """, (utcnow(),),
    ):
        name = "local" if row["worker_kind"] == "local" else row["worker_id"]
        if name in workers:
            slots = workers[name]["slots"]
            index = min(range(len(slots)), key=slots.__getitem__)
            work = _work_cost(row, remaining=True) / speed(name, row)
            slots[index] += work
            loads[name] += work
            active_counts[name] = active_counts.get(name, 0) + 1
    if active_counts.get(claimant, 0) >= len(workers[claimant]["slots"]):
        return None

    for row in conn.execute(
        """
        SELECT job.*, media.path AS media_path, media.duration_seconds,
               media.kind AS media_kind, media.processing_plan,
               media.width AS media_width, media.height AS media_height
          FROM playback_conversion_jobs job JOIN media ON media.id = job.media_id
         WHERE job.status = 'queued' AND media.duplicate_of_id IS NULL
         ORDER BY job.priority, job.created_at, job.media_id
        """
    ):
        choices = []
        cost = _work_cost(row)
        for name, worker in workers.items():
            if not path_is_covered(row["media_path"], worker["prefixes"]):
                continue
            slots = worker["slots"]
            slot = min(range(len(slots)), key=slots.__getitem__)
            work = cost / speed(name, row)
            finish = slots[slot] + work
            if name in limits and _video_work(row):
                # An NVENC pool shares a fixed encoder budget across sessions.
                # Keep aggregate pressure separately from slot availability.
                finish = max(finish, (loads[name] + work) * speed(name, row) / limits[name])
            rank = order.index(name) if name in order else len(order)
            # With no explicit preference, let the polling worker win a tie.
            choices.append((finish, rank, name != claimant, name, slot, work))
        if not choices:
            continue
        earliest = min(choice[0] for choice in choices)
        # Fractional durations can make mathematically equal scores differ by
        # floating-point noise. Preserve configured preference for those ties.
        tied = (choice for choice in choices if math.isclose(choice[0], earliest, rel_tol=1e-12, abs_tol=1e-9))
        _finish, _rank, _other, selected, slot, work = min(tied, key=lambda choice: choice[1:])
        workers[selected]["slots"][slot] += work
        loads[selected] += work
        if selected == claimant and (media_id is None or media_id == row["media_id"]):
            return row
        if media_id == row["media_id"]:
            return None
    return None


def _claim(
    conn: sqlite3.Connection,
    *,
    media_id: int | None,
    worker_kind: str,
    worker_id: str,
    lease_seconds: int,
    eligible_path_prefixes: list[str] | None = None,
    worker_priority_order: str = "",
    worker_speed_weights: str = "",
    worker_throughput_limits: str = "",
    worker_online_seconds: int = 60,
    local_worker_capacity: int = 0,
) -> dict[str, Any] | None:
    if conn.in_transaction:
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        if worker_kind == "remote":
            if conn.execute("SELECT 1 FROM conversion_worker_drains WHERE worker_id=?", (worker_id,)).fetchone():
                conn.commit()
                return None
            capacity = conn.execute(
                "SELECT concurrency FROM conversion_workers WHERE worker_id = ?", (worker_id,)
            ).fetchone()
            active = conn.execute(
                "SELECT COUNT(*) FROM playback_conversion_jobs WHERE worker_id = ? "
                "AND worker_kind = 'remote' AND status = 'running' AND lease_expires_at > ?",
                (worker_id, utcnow()),
            ).fetchone()[0]
            if capacity and active >= capacity["concurrency"]:
                conn.commit()
                return None
        params: tuple[Any, ...]
        where = "job.status = 'queued' AND media.duplicate_of_id IS NULL"
        params = ()
        if media_id is not None:
            where += " AND job.media_id = ?"
            params = (int(media_id),)
        if worker_priority_order or worker_speed_weights or worker_throughput_limits:
            row = _scheduled_job(
                conn, worker_kind=worker_kind, worker_id=worker_id, media_id=media_id,
                path_prefixes=eligible_path_prefixes, priority_order=worker_priority_order,
                speed_weights=worker_speed_weights, throughput_limits=worker_throughput_limits,
                online_seconds=worker_online_seconds,
                local_capacity=local_worker_capacity,
            )
        elif eligible_path_prefixes:
            candidates = conn.execute(
                f"""
                SELECT job.*, media.path AS media_path
                  FROM playback_conversion_jobs job
                  JOIN media ON media.id = job.media_id
                 WHERE {where}
                 ORDER BY job.priority, job.created_at, job.media_id
                """,
                params,
            )
            row = next(
                (
                    candidate
                    for candidate in candidates
                    if (not eligible_path_prefixes or path_is_covered(str(candidate["media_path"]), eligible_path_prefixes))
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
    worker_priority_order: str = "",
    worker_speed_weights: str = "",
    worker_throughput_limits: str = "",
    worker_online_seconds: int = 60,
    local_worker_capacity: int = 0,
) -> dict[str, Any] | None:
    return _claim(
        conn,
        media_id=None,
        worker_kind=worker_kind,
        worker_id=worker_id,
        lease_seconds=lease_seconds,
        eligible_path_prefixes=eligible_path_prefixes,
        worker_priority_order=worker_priority_order,
        worker_speed_weights=worker_speed_weights,
        worker_throughput_limits=worker_throughput_limits,
        worker_online_seconds=worker_online_seconds,
        local_worker_capacity=local_worker_capacity,
    )


def claim_media_job(
    conn: sqlite3.Connection,
    media_id: int,
    *,
    worker_kind: str,
    worker_id: str,
    lease_seconds: int,
    worker_priority_order: str = "",
    worker_speed_weights: str = "",
    worker_throughput_limits: str = "",
    worker_online_seconds: int = 60,
    local_worker_capacity: int = 0,
) -> dict[str, Any] | None:
    return _claim(
        conn,
        media_id=int(media_id),
        worker_kind=worker_kind,
        worker_id=worker_id,
        lease_seconds=lease_seconds,
        worker_priority_order=worker_priority_order,
        worker_speed_weights=worker_speed_weights,
        worker_throughput_limits=worker_throughput_limits,
        worker_online_seconds=worker_online_seconds,
        local_worker_capacity=local_worker_capacity,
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
               progress = CASE WHEN finalizing_at IS NULL THEN ? ELSE progress END,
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
