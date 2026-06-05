from fastapi.testclient import TestClient

from hometv import app as app_module


def test_app_routes_fall_back_to_shell() -> None:
    client = TestClient(app_module.app)
    response = client.get("/people/12")
    assert response.status_code == 200
    assert "Home TV" in response.text
    assert 'id="app"' in response.text

    notifications = client.get("/notifications")
    assert notifications.status_code == 200
    assert "Home TV" in notifications.text


def test_unknown_api_route_stays_json_404() -> None:
    client = TestClient(app_module.app)
    response = client.get("/api/not-real")
    assert response.status_code == 404
    assert response.json()["detail"] == "Not found"
