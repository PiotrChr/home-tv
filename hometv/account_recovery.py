from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from html import escape

from .config import Settings
from .email_delivery import enqueue_email


EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def normalize_email(value: str | None) -> str | None:
    email = str(value or "").strip().lower()
    if not email:
        return None
    if len(email) > 254 or not EMAIL_RE.fullmatch(email):
        raise ValueError("Enter a valid email address")
    return email


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def issue_action_token(
    conn: sqlite3.Connection,
    *,
    user_id: int,
    purpose: str,
    email: str | None,
    ttl_minutes: int,
) -> str:
    raw = secrets.token_urlsafe(32)
    now = utcnow()
    expires = (datetime.now(timezone.utc) + timedelta(minutes=max(5, ttl_minutes))).isoformat()
    conn.execute(
        "UPDATE account_action_tokens SET used_at = ? WHERE user_id = ? AND purpose = ? AND used_at IS NULL",
        (now, int(user_id), purpose),
    )
    conn.execute(
        """
        INSERT INTO account_action_tokens (
          user_id, purpose, token_hash, email, expires_at, created_at
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        (int(user_id), purpose, token_hash(raw), email, expires, now),
    )
    return raw


def action_token_row(
    conn: sqlite3.Connection,
    raw_token: str,
    purpose: str,
) -> sqlite3.Row | None:
    return conn.execute(
        """
        SELECT token.*, users.username, users.email AS current_email
          FROM account_action_tokens token
          JOIN users ON users.id = token.user_id
         WHERE token.token_hash = ?
           AND token.purpose = ?
           AND token.used_at IS NULL
           AND token.expires_at > ?
        """,
        (token_hash(raw_token), purpose, utcnow()),
    ).fetchone()


def _url(settings: Settings, path: str, token: str) -> str:
    separator = "&" if "?" in path else "?"
    return f"{settings.public_url}{path}{separator}token={token}"


def enqueue_verification_email(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    user_id: int,
    username: str,
    email: str,
    token: str,
) -> int | None:
    url = _url(settings, "/?verify-email=1", token)
    text = (
        f"Hi {username},\n\nVerify this address for HomeTV:\n{url}\n\n"
        "This link expires in 24 hours. If you did not request this, ignore this message.\n"
    )
    html = (
        f"<p>Hi {escape(username)},</p><p>Verify this address for HomeTV.</p>"
        f'<p><a href="{escape(url, quote=True)}">Verify email address</a></p>'
        "<p>This link expires in 24 hours. If you did not request this, ignore this message.</p>"
    )
    return enqueue_email(
        conn,
        recipient=email,
        subject="Verify your HomeTV email address",
        text_body=text,
        html_body=html,
        kind="verify_email",
        user_id=user_id,
        dedupe_key=f"verify-email:{token_hash(token)}",
    )


def enqueue_password_reset_email(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    user_id: int,
    username: str,
    email: str,
    token: str,
) -> int | None:
    url = _url(settings, "/?reset-password=1", token)
    text = (
        f"Hi {username},\n\nReset your HomeTV password:\n{url}\n\n"
        "This link expires in 45 minutes and can be used once. If you did not request it, ignore this message.\n"
    )
    html = (
        f"<p>Hi {escape(username)},</p><p>A password reset was requested for your HomeTV account.</p>"
        f'<p><a href="{escape(url, quote=True)}">Reset password</a></p>'
        "<p>This link expires in 45 minutes and can be used once. If you did not request it, ignore this message.</p>"
    )
    return enqueue_email(
        conn,
        recipient=email,
        subject="Reset your HomeTV password",
        text_body=text,
        html_body=html,
        kind="password_reset",
        user_id=user_id,
        dedupe_key=f"password-reset:{token_hash(token)}",
    )


def enqueue_password_changed_email(
    conn: sqlite3.Connection,
    *,
    user_id: int,
    username: str,
    email: str,
) -> int | None:
    now = utcnow()
    return enqueue_email(
        conn,
        recipient=email,
        subject="Your HomeTV password was changed",
        text_body=(
            f"Hi {username},\n\nYour HomeTV password was changed. Existing sessions and API tokens were revoked. "
            "If this was not you, contact your HomeTV administrator.\n"
        ),
        html_body=(
            f"<p>Hi {escape(username)},</p><p>Your HomeTV password was changed. Existing sessions and API tokens "
            "were revoked.</p><p>If this was not you, contact your HomeTV administrator.</p>"
        ),
        kind="security",
        user_id=user_id,
        dedupe_key=f"password-changed:{user_id}:{now}",
    )


def _privacy_hash(value: str, secret_key: str) -> str:
    return hmac.new(secret_key.encode("utf-8"), value.encode("utf-8"), hashlib.sha256).hexdigest()


def record_and_check_rate_limit(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    request_type: str,
    identifier: str,
    source: str,
    window_minutes: int = 15,
    identifier_limit: int = 3,
    source_limit: int = 10,
) -> bool:
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=window_minutes)).isoformat()
    identifier_digest = _privacy_hash(identifier.strip().lower(), settings.secret_key)
    source_digest = _privacy_hash(source.strip().lower() or "unknown", settings.secret_key)
    conn.execute("DELETE FROM auth_request_log WHERE created_at < ?", (cutoff,))
    identifier_count = conn.execute(
        "SELECT COUNT(*) AS count FROM auth_request_log WHERE request_type = ? AND identifier_hash = ? AND created_at >= ?",
        (request_type, identifier_digest, cutoff),
    ).fetchone()["count"]
    source_count = conn.execute(
        "SELECT COUNT(*) AS count FROM auth_request_log WHERE request_type = ? AND source_hash = ? AND created_at >= ?",
        (request_type, source_digest, cutoff),
    ).fetchone()["count"]
    conn.execute(
        "INSERT INTO auth_request_log (request_type, identifier_hash, source_hash, created_at) VALUES (?, ?, ?, ?)",
        (request_type, identifier_digest, source_digest, utcnow()),
    )
    return int(identifier_count) < identifier_limit and int(source_count) < source_limit
