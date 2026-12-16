import pytest
from fastapi.testclient import TestClient

from hometv import app as app_module
from hometv.config import Settings
from hometv.database import connect, init_db


@pytest.fixture
def client(tmp_path):
    settings = Settings(data_dir=tmp_path / "data")
    init_db(settings)
    with connect(settings.db_path) as conn:
        app_module.app.dependency_overrides[app_module.db] = lambda: conn
        with app_module.SCAN_JOB_LOCK:
            saved = dict(app_module.SCAN_JOBS)
            app_module.SCAN_JOBS.clear()
        try:
            client = TestClient(app_module.app)
            client.post("/api/auth/register", json={"username": "scan-user", "password": "correct horse battery staple"})
            yield client
        finally:
            app_module.app.dependency_overrides.clear()
            with app_module.SCAN_JOB_LOCK:
                app_module.SCAN_JOBS.clear()
                app_module.SCAN_JOBS.update(saved)


def test_scan_discovery_recovers_active_job_and_retains_finished_result(client):
    assert client.get("/api/libraries/scan").json() == {"active_job": None, "latest_job": None}
    job = {"id": "existing", "status": "running", "created_at": "2026-11-14T10:00:00Z", "current": 25, "total": 100}
    with app_module.SCAN_JOB_LOCK:
        app_module.SCAN_JOBS[job["id"]] = job
    snapshot = client.get("/api/libraries/scan").json()
    assert snapshot["active_job"] == job
    conflict = client.post("/api/libraries/scan")
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["job_id"] == job["id"]
    with app_module.SCAN_JOB_LOCK:
        job.update(status="complete", result={"new_movies": 3})
    snapshot = client.get("/api/libraries/scan").json()
    assert snapshot["active_job"] is None
    assert snapshot["latest_job"]["result"]["new_movies"] == 3


def test_scan_discovery_requires_authentication(client):
    client.post("/api/auth/logout")
    assert client.get("/api/libraries/scan").status_code == 401
