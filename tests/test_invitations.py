from concurrent.futures import ThreadPoolExecutor
import hashlib
import sqlite3

from fastapi.testclient import TestClient
import pytest

from hometv import app as app_module
from hometv.database import SCHEMA, connect


PASSWORD = "correct horse battery staple"


@pytest.fixture
def accounts():
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)

    def override_db():
        yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    owner = TestClient(app_module.app)
    guest = TestClient(app_module.app)
    assert owner.get("/api/auth/config").json() == {"invite_only": True, "setup_required": True}
    assert owner.post("/api/auth/register", json={"username": "owner", "password": PASSWORD}).status_code == 200
    yield conn, owner, guest
    app_module.app.dependency_overrides.clear()
    conn.close()


def signup(client, username="guest", **extra):
    return client.post("/api/auth/register", json={"username": username, "password": PASSWORD, **extra})


def invitation(owner):
    response = owner.post("/api/admin/invitations", json={"expires_in_days": 7})
    assert response.status_code == 201
    return response.json()


def test_public_registration_is_closed_even_with_legacy_setting(accounts, monkeypatch):
    conn, owner, guest = accounts
    monkeypatch.setenv("HOME_TV_OPEN_REGISTRATION", "true")
    assert guest.get("/api/auth/config").json() == {"invite_only": True, "setup_required": False}
    for extra in ({}, {"invitation_token": "invented-token"}):
        response = signup(guest, **extra)
        assert response.status_code == 403
        assert "set-cookie" not in response.headers
    assert conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 1
    assert guest.get("/api/me").status_code == 401


def test_invitation_is_hashed_single_use_and_admin_only(accounts):
    conn, owner, guest = accounts
    invite = invitation(owner)
    stored = conn.execute("SELECT * FROM user_invitations").fetchone()
    assert stored["token_hash"] == hashlib.sha256(invite["token"].encode()).hexdigest()
    assert invite["token"] not in owner.get("/api/admin/invitations").text
    assert signup(guest, invitation_token=invite["token"]).json()["role"] == "user"
    assert guest.get("/api/me").status_code == 200
    assert signup(TestClient(app_module.app), username="other", invitation_token=invite["token"]).status_code == 403
    listing = owner.get("/api/admin/invitations").json()["items"][0]
    assert listing["used_at"] and listing["used_by"] == "guest"
    assert listing["created_by"] == "owner"
    for client, expected in ((TestClient(app_module.app), 401), (guest, 403)):
        assert client.get("/api/admin/invitations").status_code == expected
        assert client.post("/api/admin/invitations", json={}).status_code == expected
        assert client.delete(f"/api/admin/invitations/{invite['id']}").status_code == expected


def test_revoked_and_expired_invitations_are_rejected(accounts):
    conn, owner, guest = accounts
    revoked = invitation(owner)
    expired = invitation(owner)
    assert owner.delete(f"/api/admin/invitations/{revoked['id']}").status_code == 200
    assert owner.delete("/api/admin/invitations/99999").status_code == 404
    conn.execute("UPDATE user_invitations SET expires_at = '2000-01-01T00:00:00+00:00' WHERE id = ?", (expired["id"],))
    conn.commit()
    for invite in (revoked, expired):
        assert signup(guest, invitation_token=invite["token"]).status_code == 403
    assert owner.post("/api/admin/invitations", json={"expires_in_days": 0}).status_code == 422
    assert owner.post("/api/admin/invitations", json={"expires_in_days": 31}).status_code == 422


def test_failed_signup_does_not_consume_invitation(accounts):
    conn, owner, guest = accounts
    invite = invitation(owner)
    assert signup(guest, username="owner", invitation_token=invite["token"]).status_code == 409
    assert conn.execute("SELECT used_at FROM user_invitations").fetchone()[0] is None
    response = signup(guest, invitation_token=invite["token"])
    assert response.status_code == 200
    user_id = response.json()["id"]
    assert conn.execute("SELECT COUNT(*) FROM user_lists WHERE user_id = ?", (user_id,)).fetchone()[0] == 2
    assert conn.execute("SELECT 1 FROM user_settings WHERE user_id = ?", (user_id,)).fetchone()


def test_concurrent_signup_only_bootstraps_one_admin_and_redeems_invite_once(tmp_path):
    path = tmp_path / "accounts.sqlite"
    with connect(path) as conn:
        conn.executescript(SCHEMA)

    def override_db():
        with connect(path) as conn:
            yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        clients = [TestClient(app_module.app), TestClient(app_module.app)]
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda pair: signup(pair[1], username=f"owner{pair[0]}"), enumerate(clients)))
        assert sorted(r.status_code for r in results) == [200, 403]
        owner = clients[next(i for i, r in enumerate(results) if r.status_code == 200)]
        invite = invitation(owner)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda n: signup(TestClient(app_module.app), username=f"guest{n}", invitation_token=invite["token"]), range(2)))
        assert sorted(r.status_code for r in results) == [200, 403]
        with connect(path) as conn:
            assert conn.execute("SELECT COUNT(*) FROM users WHERE role = 'admin'").fetchone()[0] == 1
            assert conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 2
    finally:
        app_module.app.dependency_overrides.clear()
