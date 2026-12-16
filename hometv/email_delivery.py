from __future__ import annotations

import json
import smtplib
import sqlite3
import ssl
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from typing import Any

import httpx

from .config import Settings
from .database import connect


class MailDeliveryError(RuntimeError):
    pass


@dataclass(frozen=True)
class OutboundEmail:
    to: str
    subject: str
    text_body: str
    html_body: str | None = None


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def enqueue_email(
    conn: sqlite3.Connection,
    *,
    recipient: str,
    subject: str,
    text_body: str,
    html_body: str | None = None,
    kind: str = "transactional",
    user_id: int | None = None,
    dedupe_key: str | None = None,
) -> int | None:
    recipient = recipient.strip().lower()
    if not recipient:
        return None
    now = utcnow()
    cursor = conn.execute(
        """
        INSERT INTO email_outbox (
          user_id, kind, recipient, subject, text_body, html_body, dedupe_key,
          status, attempts, next_attempt_at, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', 0, ?, ?, ?)
        ON CONFLICT(dedupe_key) DO NOTHING
        """,
        (
            user_id,
            kind[:80],
            recipient[:320],
            subject[:300],
            text_body,
            html_body,
            dedupe_key,
            now,
            now,
            now,
        ),
    )
    return int(cursor.lastrowid) if cursor.rowcount else None


def _send_resend(settings: Settings, message: OutboundEmail) -> str | None:
    payload: dict[str, Any] = {
        "from": settings.mail_from,
        "to": [message.to],
        "subject": message.subject,
        "text": message.text_body,
    }
    if message.html_body:
        payload["html"] = message.html_body
    try:
        response = httpx.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {settings.resend_api_key}"},
            json=payload,
            timeout=20,
        )
        response.raise_for_status()
        data = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise MailDeliveryError(f"Resend delivery failed: {exc}") from exc
    return str(data.get("id") or "") or None


def _send_smtp(settings: Settings, message: OutboundEmail) -> str | None:
    email = EmailMessage()
    email["From"] = settings.mail_from
    email["To"] = message.to
    email["Subject"] = message.subject
    email.set_content(message.text_body)
    if message.html_body:
        email.add_alternative(message.html_body, subtype="html")
    context = ssl.create_default_context()
    try:
        if settings.smtp_ssl:
            client: smtplib.SMTP = smtplib.SMTP_SSL(
                settings.smtp_host,
                settings.smtp_port,
                timeout=20,
                context=context,
            )
        else:
            client = smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=20)
        with client:
            client.ehlo()
            if settings.smtp_starttls and not settings.smtp_ssl:
                client.starttls(context=context)
                client.ehlo()
            client.login(settings.smtp_username, settings.smtp_password)
            client.send_message(email)
    except (OSError, smtplib.SMTPException) as exc:
        raise MailDeliveryError(f"SMTP delivery failed: {exc}") from exc
    return email.get("Message-ID")


def send_email(settings: Settings, message: OutboundEmail) -> str | None:
    if settings.mail_provider == "resend":
        return _send_resend(settings, message)
    if settings.mail_provider == "smtp":
        return _send_smtp(settings, message)
    if settings.mail_provider == "console":
        print(f"email queued for {message.to}: {message.subject}", flush=True)
        return "console"
    raise MailDeliveryError("Email delivery is not configured")


def _claim_next(conn: sqlite3.Connection) -> sqlite3.Row | None:
    now = utcnow()
    stale = (datetime.now(timezone.utc) - timedelta(minutes=15)).isoformat()
    conn.execute(
        """
        UPDATE email_outbox
           SET status = 'pending', locked_at = NULL, updated_at = ?
         WHERE status = 'sending' AND locked_at < ?
        """,
        (now, stale),
    )
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    row = conn.execute(
        """
        SELECT * FROM email_outbox
         WHERE status = 'pending' AND next_attempt_at <= ?
         ORDER BY created_at, id
         LIMIT 1
        """,
        (now,),
    ).fetchone()
    if not row:
        conn.commit()
        return None
    cursor = conn.execute(
        "UPDATE email_outbox SET status = 'sending', locked_at = ?, updated_at = ? WHERE id = ? AND status = 'pending'",
        (now, now, int(row["id"])),
    )
    conn.commit()
    return row if cursor.rowcount == 1 else None


def deliver_one(settings: Settings) -> bool:
    with connect(settings.db_path) as conn:
        row = _claim_next(conn)
        if not row:
            return False
        message = OutboundEmail(
            to=str(row["recipient"]),
            subject=str(row["subject"]),
            text_body=str(row["text_body"]),
            html_body=str(row["html_body"]) if row["html_body"] else None,
        )
        try:
            provider_id = send_email(settings, message)
        except Exception as exc:
            attempts = int(row["attempts"] or 0) + 1
            terminal = attempts >= max(1, int(settings.mail_max_attempts))
            delay = min(3600, 15 * (2 ** min(attempts - 1, 8)))
            next_attempt = (datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat()
            conn.execute(
                """
                UPDATE email_outbox
                   SET status = ?, attempts = ?, next_attempt_at = ?, last_error = ?,
                       locked_at = NULL, updated_at = ?
                 WHERE id = ?
                """,
                (
                    "failed" if terminal else "pending",
                    attempts,
                    next_attempt,
                    str(exc)[-2000:],
                    utcnow(),
                    int(row["id"]),
                ),
            )
            conn.commit()
            return True
        conn.execute(
            """
            UPDATE email_outbox
               SET status = 'sent', provider_id = ?, sent_at = ?, locked_at = NULL,
                   last_error = NULL,
                   text_body = CASE WHEN kind IN ('password_reset', 'verify_email') THEN '' ELSE text_body END,
                   html_body = CASE WHEN kind IN ('password_reset', 'verify_email') THEN NULL ELSE html_body END,
                   updated_at = ?
             WHERE id = ?
            """,
            (provider_id, utcnow(), utcnow(), int(row["id"])),
        )
        conn.commit()
        return True


class EmailDispatcher:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.stop = threading.Event()
        self._wake = threading.Event()
        self.thread: threading.Thread | None = None

    def start(self) -> None:
        if not self.settings.mail_enabled or self.thread and self.thread.is_alive():
            return
        self.thread = threading.Thread(target=self._run, name="home-tv-email", daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.stop.set()
        self._wake.set()
        if self.thread:
            self.thread.join(timeout=5)

    def wake(self) -> None:
        self._wake.set()

    def _run(self) -> None:
        poll = max(1, int(self.settings.mail_poll_seconds))
        while not self.stop.is_set():
            self._wake.clear()
            try:
                delivered = deliver_one(self.settings)
            except (OSError, sqlite3.Error, json.JSONDecodeError):
                delivered = False
            if not delivered and not self.stop.is_set():
                self._wake.wait(poll)
