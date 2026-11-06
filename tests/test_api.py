from fastapi.testclient import TestClient

from app.config import Settings
from app.main import app

client = TestClient(app)


def test_healthz():
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


def test_readyz(monkeypatch):
    from app.config import get_settings

    monkeypatch.setenv("DATABASE_URL", "")
    get_settings.cache_clear()
    r = client.get("/readyz")
    get_settings.cache_clear()
    assert r.status_code == 503, "AC-READY-NOCONFIG"
    assert r.json() == {"status": "unavailable"}


def test_bootstrap():
    r = client.get("/internal/bootstrap")
    assert r.status_code == 200
    assert r.json() == {
        "service": "ureka-chat",
        "status": "local-implementation",
        "businessFeatures": "must-local",
    }


def test_settings_does_not_load_parent_env(tmp_path, monkeypatch):
    parent = tmp_path / "workspace"
    parent.mkdir()
    repo = parent / "ureka-chat"
    repo.mkdir()
    (parent / ".env").write_text("SERVICE_NAME=wrong\n", encoding="utf-8")
    monkeypatch.chdir(repo)
    monkeypatch.delenv("SERVICE_NAME", raising=False)
    assert Settings().service_name == "ureka-chat"
