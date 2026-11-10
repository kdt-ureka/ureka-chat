import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.main import app


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"])
def test_api_docs_opt_in(monkeypatch, enabled, path):
    monkeypatch.setenv("API_DOCS_ENABLED", str(enabled).lower())
    get_settings.cache_clear()
    try:
        response = TestClient(app).get(path)
        assert response.status_code == (200 if enabled else 404)
        assert TestClient(app).get("/healthz").status_code == 200
    finally:
        get_settings.cache_clear()
