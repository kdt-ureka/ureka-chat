import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import httpx
import jwt
import psycopg
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from app.config import get_settings
from app.main import app

GENRES = [str(uuid4()) for _ in range(3)]
SYSTEM = str(uuid4())


@pytest.fixture
def api(request, monkeypatch, isolated_database):
    import os

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = (
        key.public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        .decode()
    )
    monkeypatch.setenv("AUTH_CONTRACT_MODE", "local-fixture")
    monkeypatch.setenv("API_DOCS_ENABLED", "true")
    monkeypatch.setenv("JWT_PUBLIC_KEY", public)
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", "local-test-token")
    if getattr(request, "param", None) is not None:
        monkeypatch.setenv("CHAT_API_DB_POOL_SIZE", str(request.param))
    monkeypatch.setenv("CHAT_METRICS_TOKEN", "metrics-test-token")
    monkeypatch.setenv("AI_MODE", "local-fixture")
    monkeypatch.setenv("AI_API_KEY", "synthetic-only")
    get_settings.cache_clear()
    url = os.environ["TEST_DATABASE_URL"].replace("postgresql+psycopg:", "postgresql:")
    with psycopg.connect(url) as conn:
        conn.execute("TRUNCATE chat.participants, chat.personas, chat.subject_cleanup_receipts CASCADE")
        conn.execute(
            "INSERT INTO chat.personas(persona_id,kind,display_name,definition) VALUES (%s,'SYSTEM','System','{}')",
            (SYSTEM,),
        )

    def provider(request):
        if request.url.path == "/api/content/v1/catalogs":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "genres": [{"id": g, "contentTypeId": "movie"} for g in GENRES],
                        "contentTypes": [{"contentTypeId": "movie", "available": True}],
                        "otts": [],
                        "eras": [],
                        "situations": [],
                        "moods": [],
                    }
                },
            )
        if request.url.path == "/internal/v1/persona-profiles":
            assert request.headers["X-Internal-Token"] == "local-test-token"
            return httpx.Response(
                200, json={"name": "Guide", "description": "test", "personaInstructions": "test"}
            )
        return httpx.Response(503)

    app.state.provider_transport = httpx.MockTransport(provider)

    def ai(request):
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": json.dumps(
                                        {
                                            "name": "Guide",
                                            "description": "test",
                                            "personaInstructions": "test",
                                        }
                                    )
                                }
                            ]
                        }
                    }
                ]
            },
        )

    app.state.ai_transport = httpx.MockTransport(ai)
    actor, user = str(uuid4()), str(uuid4())

    def token(kind="MEMBER", **overrides):
        claims = {
            "sub": user if kind == "MEMBER" else actor,
            "actor_id": actor,
            "typ": "access" if kind == "MEMBER" else "guest",
            "exp": datetime.now(timezone.utc) + timedelta(minutes=15),
            "iat": datetime.now(timezone.utc),
            "iss": "ureka-auth",
        }
        if kind == "MEMBER":
            claims["fid"] = str(uuid4())
        claims.update(overrides)
        return jwt.encode(claims, key, algorithm="RS256")

    with TestClient(app, raise_server_exceptions=False) as client:
        yield client, {"Authorization": "Bearer " + token()}, token, url
    del app.state.provider_transport
    if hasattr(app.state, "ai_transport"):
        del app.state.ai_transport
    get_settings.cache_clear()


def test_auth_required(api):
    client, _, _, _ = api
    response = client.get("/api/chat/v1/personas")
    assert response.status_code == 401, "AC-T03-PROTECTED"


def test_expired_signature_rejected(api):
    client, _, token, _ = api
    response = client.get("/api/chat/v1/personas", headers={"Authorization": "Bearer " + token(exp=0)})
    assert response.status_code == 401, "AC-T03-EXPIRED"


def test_persona_list(api):
    client, headers, _, _ = api
    response = client.get("/api/chat/v1/personas", headers=headers)
    assert response.status_code == 200, "AC-T06-PROTECTED"
    assert response.json()["data"]["customPersona"] is None
    assert [p["personaId"] for p in response.json()["data"]["systemPersonas"]] == [SYSTEM], "AC-T06-LIST"


def test_create_and_replay(api):
    client, headers, _, _ = api
    headers = {**headers, "Idempotency-Key": str(uuid4())}
    body = {"genreIds": GENRES, "ottProviderIds": []}
    response = client.post("/api/chat/v1/personas", json=body, headers=headers)
    assert response.status_code == 201, "AC-T08-PROTECTED"
    repeated = client.post("/api/chat/v1/personas", json=body, headers=headers)
    assert repeated.status_code == 201, "AC-T08-REPLAY"
    assert repeated.json()["data"] == response.json()["data"]
    changed = client.post("/api/chat/v1/personas", json={"genreIds": GENRES[::-1]}, headers=headers)
    assert changed.status_code == 409
    other = client.post(
        "/api/chat/v1/personas", json=body, headers={**headers, "Idempotency-Key": str(uuid4())}
    )
    assert other.status_code == 409


def test_invalid_genres_no_creation(api):
    client, headers, _, _ = api
    response = client.post(
        "/api/chat/v1/personas",
        json={"genreIds": [str(uuid4())]},
        headers={**headers, "Idempotency-Key": str(uuid4())},
    )
    assert response.status_code == 400, "AC-T07-PROTECTED"
    assert response.json()["error"]["code"] == "COMMON_INVALID_INPUT"


def test_duplicate_genres_rejected(api):
    client, headers, _, _ = api
    response = client.post(
        "/api/chat/v1/personas",
        json={"genreIds": [GENRES[0]] * 3},
        headers={**headers, "Idempotency-Key": str(uuid4())},
    )
    assert response.status_code == 400, "AC-T05-PROTECTED"


def test_guest_cannot_create(api):
    client, _, token, _ = api
    response = client.post(
        "/api/chat/v1/personas",
        json={"genreIds": GENRES},
        headers={"Authorization": "Bearer " + token("GUEST"), "Idempotency-Key": str(uuid4())},
    )
    assert response.status_code == 403, "AC-T03-GUEST"


def test_quota_query(api):
    client, headers, _, _ = api
    response = client.get("/api/chat/v1/message-quota", headers=headers)
    assert response.status_code == 200, "AC-T24-PROTECTED"
    assert response.json()["data"]["chatQuota"]["remaining"] == 30, "AC-T24-QUOTA"
    assert response.json()["data"]["genreRecommendationQuota"]["remaining"] == 10


def test_internal_requires_token(api):
    client, _, _, _ = api
    response = client.put(
        "/internal/v1/subject-cleanups/" + str(uuid4()),
        json={"subjectKind": "MEMBER", "subjectId": str(uuid4()), "actorId": str(uuid4())},
    )
    assert response.status_code == 401, "AC-T04-PROTECTED"


@pytest.mark.parametrize(
    "body",
    [
        {"subjectKind": "MEMBER", "subjectId": str(uuid4())},
        {"subjectKind": "MEMBER", "subjectId": str(uuid4()), "actorId": "invalid"},
        {"subjectKind": "GUEST", "subjectId": str(uuid4()), "actorId": str(uuid4())},
    ],
)
def test_invalid_cleanup_actor_returns400(api, body):
    client, _, _, _ = api
    response = client.put(
        "/internal/v1/subject-cleanups/" + str(uuid4()),
        json=body,
        headers={"X-Internal-Token": "local-test-token"},
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "COMMON_INVALID_INPUT"


def test_malformed_path_is_404(api):
    client, headers, _, _ = api
    response = client.get("/api/chat/v1/conversations/invalid", headers=headers)
    assert response.status_code == 404, "AC-PATH-MALFORMED"


@pytest.mark.parametrize("api", [1], indirect=True)
def test_persona_metrics_are_written_with_only_one_pool_connection(api):
    client, headers, _, url = api
    with psycopg.connect(url) as conn:
        conn.execute("DELETE FROM chat.llm_metrics WHERE stage='persona'")
    response = client.post(
        "/api/chat/v1/personas",
        json={"genreIds": GENRES},
        headers={**headers, "Idempotency-Key": str(uuid4())},
    )
    assert response.status_code == 201
    with psycopg.connect(url) as conn:
        assert conn.execute(
            "SELECT calls FROM chat.llm_metrics WHERE stage='persona' AND outcome='success'"
        ).fetchone() == (1,)


def test_persona_limit_is_acquired_before_creation(monkeypatch):
    import asyncio

    from fastapi import FastAPI

    from app.adapters.auth import Actor
    from app.main import lifespan
    from app.schemas.personas import Preferences
    from app.services import personas

    async def check():
        test_app = FastAPI()
        release = asyncio.Event()
        two_started = asyncio.Event()
        started = 0

        async def create(*_):
            nonlocal started
            started += 1
            if started == 2:
                two_started.set()
            await release.wait()
            return {}, 201

        monkeypatch.setattr(personas, "_create_persona", create)
        actor = Actor(str(uuid4()), "MEMBER", str(uuid4()), None)
        body = Preferences(genreIds=GENRES)
        async with lifespan(test_app), asyncio.timeout(2), asyncio.TaskGroup() as tasks:
            for _ in range(3):
                tasks.create_task(personas.create_persona(test_app, actor, body, str(uuid4())))
            await two_started.wait()
            assert started == 2
            release.set()
        assert started == 3

    asyncio.run(check())
