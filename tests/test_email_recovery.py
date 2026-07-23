from __future__ import annotations

import re
import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

from hometv import app as app_module
from hometv import email_delivery
from hometv.config import Settings
from hometv.database import connect, init_db
from hometv.email_delivery import deliver_one, enqueue_email


def configured_settings(tmp_path: Path) -> Settings:
    return Settings(
        data_dir=tmp_path / "data",
        public_url="https://hometv.example.test",
        mail_provider="console",
        mail_from="HomeTV <notifications@example.test>",
    )


def client_for(conn: sqlite3.Connection, settings: Settings):
    previous = app_module.settings
    app_module.settings = settings

    def override_db():
        yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    client = TestClient(app_module.app)

    def close() -> None:
        app_module.app.dependency_overrides.clear()
        app_module.settings = previous

    return client, close


def reset_token_from_outbox(conn: sqlite3.Connection) -> str:
    body = conn.execute(
        "SELECT text_body FROM email_outbox WHERE kind = 'password_reset' ORDER BY id DESC LIMIT 1"
    ).fetchone()["text_body"]
    match = re.search(r"[?&]token=([^\s]+)", str(body))
    assert match
    return match.group(1)


def action_token_from_outbox(conn: sqlite3.Connection, kind: str) -> str:
    body = conn.execute(
        "SELECT text_body FROM email_outbox WHERE kind = ? ORDER BY id DESC LIMIT 1",
        (kind,),
    ).fetchone()["text_body"]
    match = re.search(r"[?&]token=([^\s]+)", str(body))
    assert match
    return match.group(1)


def test_verified_email_password_reset_is_one_time_and_revokes_access(tmp_path: Path) -> None:
    settings = configured_settings(tmp_path)
    init_db(settings)
    conn = connect(settings.db_path)
    client, close = client_for(conn, settings)
    try:
        registered = client.post(
            "/api/auth/register",
            json={
                "username": "owner",
                "password": "correct horse battery staple",
                "email": "Owner@Example.com",
            },
        )
        assert registered.status_code == 200
        user_id = int(registered.json()["id"])
        conn.execute("UPDATE users SET email_verified_at = '2026-01-01T00:00:00+00:00' WHERE id = ?", (user_id,))
        token_response = client.post("/api/tokens", json={"name": "script", "scope": "api"})
        assert token_response.status_code == 200
        api_token = token_response.json()["token"]
        conn.commit()

        requested = client.post("/api/auth/forgot-password", json={"identifier": "OWNER@example.com"})
        assert requested.status_code == 202
        assert requested.json() == {"status": "accepted"}
        raw_token = reset_token_from_outbox(conn)
        stored = conn.execute(
            "SELECT token_hash FROM account_action_tokens WHERE purpose = 'password_reset' AND used_at IS NULL"
        ).fetchone()["token_hash"]
        assert raw_token not in stored

        reset = client.post(
            "/api/auth/reset-password",
            json={"token": raw_token, "password": "a new correct horse battery"},
        )
        assert reset.status_code == 200
        assert client.get("/api/me").status_code == 401
        assert client.get("/api/me", headers={"Authorization": f"Bearer {api_token}"}).status_code == 401
        assert client.post(
            "/api/auth/reset-password",
            json={"token": raw_token, "password": "another correct horse battery"},
        ).status_code == 400
        assert client.post(
            "/api/auth/login",
            json={"username": "owner", "password": "a new correct horse battery"},
        ).status_code == 200
    finally:
        close()
        conn.close()


def test_forgot_password_does_not_disclose_unknown_or_unverified_accounts(tmp_path: Path) -> None:
    settings = configured_settings(tmp_path)
    init_db(settings)
    conn = connect(settings.db_path)
    client, close = client_for(conn, settings)
    try:
        assert client.post(
            "/api/auth/register",
            json={"username": "viewer", "password": "correct horse battery staple", "email": "viewer@example.com"},
        ).status_code == 200
        before = conn.execute("SELECT COUNT(*) AS count FROM email_outbox WHERE kind = 'password_reset'").fetchone()["count"]
        unknown = client.post("/api/auth/forgot-password", json={"identifier": "missing@example.com"})
        unverified = client.post("/api/auth/forgot-password", json={"identifier": "viewer@example.com"})
        assert unknown.status_code == unverified.status_code == 202
        assert unknown.json() == unverified.json() == {"status": "accepted"}
        after = conn.execute("SELECT COUNT(*) AS count FROM email_outbox WHERE kind = 'password_reset'").fetchone()["count"]
        assert after == before
    finally:
        close()
        conn.close()


def test_verified_user_can_opt_into_durable_notification_email(tmp_path: Path) -> None:
    settings = configured_settings(tmp_path)
    init_db(settings)
    conn = connect(settings.db_path)
    client, close = client_for(conn, settings)
    try:
        registered = client.post(
            "/api/auth/register",
            json={
                "username": "viewer",
                "password": "correct horse battery staple",
                "email": "viewer@example.com",
            },
        )
        user_id = int(registered.json()["id"])
        verification_token = action_token_from_outbox(conn, "verify_email")
        assert client.post(
            "/api/auth/verify-email",
            json={"token": verification_token},
        ).status_code == 200
        enabled = client.patch(
            "/api/settings",
            json={"email_notifications_enabled": True},
        )
        assert enabled.status_code == 200

        app_module.create_notification(
            conn,
            user_id,
            "friend_request",
            "New friend request",
            "Someone would like to connect.",
        )
        conn.commit()

        notification = conn.execute(
            "SELECT * FROM email_outbox WHERE kind = 'notification' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert notification["recipient"] == "viewer@example.com"
        assert notification["status"] == "pending"
        assert settings.public_url in notification["text_body"]
    finally:
        close()
        conn.close()


def test_email_outbox_retries_and_scrubs_action_links_after_delivery(tmp_path: Path, monkeypatch) -> None:
    settings = configured_settings(tmp_path)
    init_db(settings)
    with connect(settings.db_path) as conn:
        enqueue_email(
            conn,
            recipient="viewer@example.com",
            subject="Reset",
            text_body="secret reset URL",
            html_body="<p>secret reset URL</p>",
            kind="password_reset",
            dedupe_key="reset:1",
        )
        conn.commit()

    attempts = 0

    def flaky(_settings, _message):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("temporary outage")
        return "provider-123"

    monkeypatch.setattr(email_delivery, "send_email", flaky)
    assert deliver_one(settings)
    with connect(settings.db_path) as conn:
        row = conn.execute("SELECT * FROM email_outbox").fetchone()
        assert row["status"] == "pending"
        conn.execute("UPDATE email_outbox SET next_attempt_at = '2000-01-01T00:00:00+00:00'")
        conn.commit()
    assert deliver_one(settings)
    with connect(settings.db_path) as conn:
        row = conn.execute("SELECT * FROM email_outbox").fetchone()
        assert row["status"] == "sent"
        assert row["provider_id"] == "provider-123"
        assert row["text_body"] == ""
        assert row["html_body"] is None


def test_init_db_upgrades_legacy_user_table_before_email_index(tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path / "data")
    settings.data_dir.mkdir(parents=True)
    legacy = sqlite3.connect(settings.db_path)
    legacy.execute(
        "CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE, password_hash TEXT NOT NULL, role TEXT NOT NULL, created_at TEXT NOT NULL)"
    )
    legacy.commit()
    legacy.close()

    init_db(settings)

    with connect(settings.db_path) as conn:
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(users)").fetchall()}
        assert {"email", "email_verified_at", "session_version"}.issubset(columns)
