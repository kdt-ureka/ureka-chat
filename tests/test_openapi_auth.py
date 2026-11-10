from fastapi.testclient import TestClient

from app.config import get_settings
from app.main import app


def test_swagger_declares_http_bearer_security(monkeypatch):
    monkeypatch.setenv("API_DOCS_ENABLED", "true")
    get_settings.cache_clear()
    document = TestClient(app).get("/openapi.json").json()
    schemes = document.get("components", {}).get("securitySchemes", {})
    bearer_names = {
        name
        for name, scheme in schemes.items()
        if scheme.get("type") == "http" and scheme.get("scheme") == "bearer"
    }
    assert bearer_names, "AC-SWAGGER-BEARER"
    for path, method in [
        ("/api/chat/v1/recommendations", "post"),
        ("/api/chat/v1/personas", "get"),
        ("/api/chat/v1/personas/{persona_id}/chat-requests", "post"),
    ]:
        operation = document["paths"][path][method]
        assert any(
            name in requirement for requirement in operation.get("security", []) for name in bearer_names
        ), "AC-SWAGGER-BEARER"
        assert not any(
            p["name"].lower() == "authorization" and p["in"] == "header"
            for p in operation.get("parameters", [])
        ), "AC-SWAGGER-BEARER"
