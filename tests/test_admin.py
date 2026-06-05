import sqlite3

from fastapi.testclient import TestClient

from hometv import app as app_module
from hometv.database import SCHEMA


def test_admin_only_routes_reject_regular_users() -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)

    def override_db():
        yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        client = TestClient(app_module.app)
        owner = client.post("/api/auth/register", json={"username": "owner", "password": "correct horse battery staple"})
        assert owner.status_code == 200
        assert owner.json()["role"] == "admin"

        regular = client.post("/api/auth/register", json={"username": "regular", "password": "correct horse battery staple"})
        assert regular.status_code == 200
        assert regular.json()["role"] == "user"

        assert client.get("/api/downloads").status_code == 403
        assert client.post("/api/libraries/scan").status_code == 403

        login_owner = client.post("/api/auth/login", json={"username": "owner", "password": "correct horse battery staple"})
        assert login_owner.status_code == 200
        assert client.get("/api/downloads").status_code == 200
    finally:
        app_module.app.dependency_overrides.clear()
        conn.close()


def test_configured_admin_usernames_are_promoted() -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    original_admin_users = app_module.settings.admin_users
    object.__setattr__(app_module.settings, "admin_users", "namedadmin")

    def override_db():
        yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        client = TestClient(app_module.app)
        owner = client.post("/api/auth/register", json={"username": "owner", "password": "correct horse battery staple"})
        assert owner.status_code == 200

        named = client.post("/api/auth/register", json={"username": "namedadmin", "password": "correct horse battery staple"})
        assert named.status_code == 200
        assert named.json()["role"] == "admin"
    finally:
        object.__setattr__(app_module.settings, "admin_users", original_admin_users)
        app_module.app.dependency_overrides.clear()
        conn.close()
