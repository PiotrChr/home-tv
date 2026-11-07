import sqlite3

from fastapi.testclient import TestClient

from hometv import app as app_module
from hometv.database import SCHEMA


def memory_db():
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


def test_api_tokens_support_bearer_access_and_revoke() -> None:
    conn = memory_db()

    def override_db():
        yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        client = TestClient(app_module.app)
        register = client.post("/api/auth/register", json={"username": "token-user", "password": "correct horse battery staple"})
        assert register.status_code == 200

        created = client.post("/api/tokens", json={"name": "Automation"})
        assert created.status_code == 200
        token = created.json()["token"]
        token_id = created.json()["item"]["id"]
        assert token.startswith("htv_")
        assert created.json()["item"]["revoked"] is False

        token_client = TestClient(app_module.app)
        headers = {"Authorization": f"Bearer {token}"}
        me = token_client.get("/api/me", headers=headers)
        assert me.status_code == 200
        assert me.json()["username"] == "token-user"
        assert me.json()["auth_method"] == "api_token"

        new_list = token_client.post("/api/lists", json={"name": "API Watchlist"}, headers=headers)
        assert new_list.status_code == 200
        assert new_list.json()["name"] == "API Watchlist"

        listed = client.get("/api/tokens").json()["items"]
        assert listed[0]["last_used_at"] is not None

        revoked = client.delete(f"/api/tokens/{token_id}")
        assert revoked.status_code == 200
        rejected = token_client.get("/api/me", headers=headers)
        assert rejected.status_code == 401
    finally:
        app_module.app.dependency_overrides.clear()
        conn.close()


def test_swagger_and_mcp_are_exposed_for_token_auth() -> None:
    conn = memory_db()

    def override_db():
        yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        client = TestClient(app_module.app)
        assert client.post("/api/auth/register", json={"username": "docs-user", "password": "correct horse battery staple"}).status_code == 200
        token = client.post("/api/tokens", json={"name": "MCP"}).json()["token"]
        headers = {"Authorization": f"Bearer {token}"}

        docs = client.get("/api/docs", follow_redirects=False)
        assert docs.status_code in {307, 308}
        assert docs.headers["location"] == "/docs"

        openapi = client.get("/openapi.json").json()
        assert "/mcp" in openapi["paths"]
        assert "HTTPBearer" in openapi["components"]["securitySchemes"]

        info = client.get("/mcp", headers=headers)
        assert info.status_code == 200
        assert info.json()["transport"] == "streamable-http"
    finally:
        app_module.app.dependency_overrides.clear()
        conn.close()


def test_mcp_tools_manage_lists_and_admin_movie_requests() -> None:
    conn = memory_db()

    def override_db():
        yield conn

    app_module.app.dependency_overrides[app_module.db] = override_db
    try:
        admin = TestClient(app_module.app)
        regular = TestClient(app_module.app)
        assert admin.post("/api/auth/register", json={"username": "owner", "password": "correct horse battery staple"}).status_code == 200
        assert regular.post("/api/auth/register", json={"username": "requester", "password": "correct horse battery staple", "invitation_token": admin.post("/api/admin/invitations", json={}).json()["token"]}).status_code == 200
        request_id = regular.post("/api/movie-requests", json={"title": "MCP Wanted", "year": "2026"}).json()["request"]["id"]
        token = admin.post("/api/tokens", json={"name": "MCP"}).json()["token"]
        headers = {"Authorization": f"Bearer {token}"}

        initialize = admin.post(
            "/mcp",
            headers=headers,
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        )
        assert initialize.status_code == 200
        assert initialize.json()["result"]["capabilities"]["tools"] == {"listChanged": False}

        tools = admin.post(
            "/mcp",
            headers=headers,
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        ).json()
        tool_names = {tool["name"] for tool in tools["result"]["tools"]}
        assert {"create_list", "list_movie_requests", "update_movie_request"}.issubset(tool_names)

        created_list = admin.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "create_list", "arguments": {"name": "MCP List"}},
            },
        ).json()
        assert created_list["result"]["structuredContent"]["name"] == "MCP List"

        requests = admin.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "list_movie_requests", "arguments": {"status": "pending"}},
            },
        ).json()
        assert requests["result"]["structuredContent"]["items"][0]["id"] == request_id

        handled = admin.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "update_movie_request", "arguments": {"request_id": request_id, "status": "handled"}},
            },
        ).json()
        assert handled["result"]["structuredContent"]["request"]["status"] == "handled"
    finally:
        app_module.app.dependency_overrides.clear()
        conn.close()
