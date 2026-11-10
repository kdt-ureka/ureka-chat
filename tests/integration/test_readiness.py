from fastapi.testclient import TestClient

from app.main import app


def test_unavailable_database_is_not_ready(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://invalid:invalid@127.0.0.1:1/missing")
    from app.config import get_settings

    get_settings.cache_clear()
    with TestClient(app) as client:
        response = client.get("/readyz")
    get_settings.cache_clear()
    assert response.status_code == 503, "AC-T01-PROTECTED"
    assert response.json()["status"] == "unavailable"


def test_database_is_ready():
    with TestClient(app) as client:
        assert client.get("/readyz").status_code == 200, "AC-READY-CONNECTED"
