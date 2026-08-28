import hashlib

from fastapi.testclient import TestClient

from hometv import app as app_module


def test_app_routes_fall_back_to_shell() -> None:
    client = TestClient(app_module.app)
    response = client.get("/people/12")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["pragma"] == "no-cache"
    assert "Home TV" in response.text
    assert 'id="app"' in response.text
    assert "{{ASSET_VERSION}}" not in response.text
    assert f'/assets/styles.css?v={app_module.STATIC_ASSET_VERSION}' in response.text
    assert f'/assets/app.js?v={app_module.STATIC_ASSET_VERSION}' in response.text
    assert response.text.count("<h3>Recently watched</h3>") == 1
    assert 'id="recent-grid"' not in response.text
    assert "dashboard-rails" in response.text
    assert 'id="continue-grid"' in response.text
    assert "media-rail" in response.text
    assert response.text.index("dashboard-rails") < response.text.index("dashboard-lists-section")
    assert response.text.index('id="new-movies-grid"') < response.text.index('id="dashboard-lists"')
    assert response.text.index('id="bar-seek"') < response.text.index('id="bar-play"')

    notifications = client.get("/notifications")
    assert notifications.status_code == 200
    assert "Home TV" in notifications.text


def test_static_asset_version_covers_the_html_css_and_javascript() -> None:
    digest = hashlib.sha256()
    for filename in app_module.STATIC_SHELL_FILES:
        digest.update(filename.encode("utf-8"))
        digest.update(b"\0")
        digest.update((app_module.STATIC_DIR / filename).read_bytes())
    assert app_module.STATIC_ASSET_VERSION == digest.hexdigest()[:16]


def test_unknown_api_route_stays_json_404() -> None:
    client = TestClient(app_module.app)
    response = client.get("/api/not-real")
    assert response.status_code == 404
    assert response.json()["detail"] == "Not found"
