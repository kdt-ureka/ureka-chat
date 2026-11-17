import asyncio
import json
from uuid import uuid4

import httpx
import jwt
import psycopg
import pytest

from app.adapters.auth import Actor
from app.main import app
from app.schemas.chat import ChatInput
from app.services.chat import accept_chat
from tests.integration.test_persona_api import GENRES

BASE = "/api/chat/v1"
OTT = str(uuid4())
ERA = str(uuid4())


def create(client, headers):
    response = client.post(
        f"{BASE}/personas", json={"genreIds": GENRES}, headers={**headers, "Idempotency-Key": str(uuid4())}
    )
    assert response.status_code == 201
    return response.json()["data"]["persona"]["personaId"]


def accept(headers, persona, key=None):
    claims = jwt.decode(headers["Authorization"].split()[1], options={"verify_signature": False})
    actor = Actor(claims["actor_id"], "MEMBER", claims["sub"], None)
    return asyncio.run(accept_chat(actor, persona, ChatInput(text="추천"), key or str(uuid4()), app=app))[0]


def catalog():
    app.state.provider_transport = httpx.MockTransport(
        lambda r: httpx.Response(
            200,
            json={
                "data": {
                    "otts": [{"ottProviderId": OTT, "label": "넷플릭스"}],
                    "eras": [{"id": ERA}],
                    "genres": [{"id": g, "contentTypeId": "movie"} for g in GENRES],
                    "contentTypes": [{"contentTypeId": "movie", "available": True}],
                }
            },
        )
    )


def test_activity_and_empty_preferences(api):
    client, headers, _, url = api
    r = client.get(f"{BASE}/users/me/activity", headers=headers)
    assert r.status_code == 200
    assert r.json()["data"] == {"watchedCount": 0}
    assert client.get(f"{BASE}/users/me/preferences", headers=headers).json()["data"] == {
        "preferences": {"genreIds": [], "ottProviderIds": [], "eraIds": []}
    }
    actor = jwt.decode(headers["Authorization"].split()[1], options={"verify_signature": False})["actor_id"]
    with psycopg.connect(url) as conn:
        conn.execute(
            "INSERT INTO chat.watch_click_summaries(actor_id,content_id,last_ott_provider_id) VALUES (%s,%s,%s)",
            (actor, str(uuid4()), OTT),
        )
    assert client.get(f"{BASE}/users/me/activity", headers=headers).json()["data"]["watchedCount"] == 1


@pytest.mark.parametrize(
    "path,method", [("activity", "get"), ("preferences", "get"), ("preferences", "patch")]
)
def test_mypage_member_only(api, path, method):
    client, _, token, _ = api
    kwargs = {"json": {"ottProviderIds": []}} if method == "patch" else {}
    assert getattr(client, method)(f"{BASE}/users/me/{path}", **kwargs).status_code == 401
    r = getattr(client, method)(
        f"{BASE}/users/me/{path}", headers={"Authorization": "Bearer " + token("GUEST")}, **kwargs
    )
    assert r.status_code == 403


def test_patch_ott_and_next_snapshot(api):
    client, headers, _, url = api
    persona = create(client, headers)
    catalog()
    r = client.patch(f"{BASE}/users/me/preferences", headers=headers, json={"ottProviderIds": [OTT]})
    assert r.status_code == 200
    expected = {"genreIds": GENRES, "ottProviderIds": [OTT], "eraIds": []}
    assert r.json()["data"]["preferences"] == expected
    assert (
        client.get(f"{BASE}/users/me/preferences", headers=headers).json()["data"]["preferences"] == expected
    )
    # Public persona projection and the next immutable recommendation snapshot agree.
    assert (
        client.get(f"{BASE}/personas", headers=headers).json()["data"]["customPersona"]["preferences"]
        == expected
    )
    accept(headers, persona)
    with psycopg.connect(url) as conn:
        snap = conn.execute("SELECT input_snapshot FROM chat.chat_requests").fetchone()[0]
        assert snap["selectedOttProviderIds"] == [OTT]
    r = client.patch(f"{BASE}/users/me/preferences", headers=headers, json={"ottProviderIds": []})
    assert r.status_code == 200 and r.json()["data"]["preferences"]["ottProviderIds"] == []
    with psycopg.connect(url) as conn:
        assert conn.execute("SELECT input_snapshot FROM chat.chat_requests").fetchone()[0] == snap


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"ottProviderIds": None},
        {"ottProviderIds": [OTT, OTT]},
        {"ottProviderIds": ["bad"]},
        {"ottProviderIds": [str(uuid4())]},
        {"ottProviderIds": [], "genreIds": GENRES},
    ],
)
def test_patch_invalid_atomic(api, body):
    client, headers, _, _ = api
    catalog()
    assert (
        client.patch(
            f"{BASE}/users/me/preferences", headers=headers, json={"ottProviderIds": [OTT]}
        ).status_code
        == 200
    )
    r = client.patch(f"{BASE}/users/me/preferences", headers=headers, json=body)
    assert r.status_code == 400
    assert client.get(f"{BASE}/users/me/preferences", headers=headers).json()["data"]["preferences"][
        "ottProviderIds"
    ] == [OTT]


def test_patch_dependency_failure_preserves_settings(api):
    client, headers, _, _ = api
    catalog()
    assert (
        client.patch(
            f"{BASE}/users/me/preferences", headers=headers, json={"ottProviderIds": [OTT]}
        ).status_code
        == 200
    )
    app.state.provider_transport = httpx.MockTransport(lambda r: httpx.Response(503))
    assert (
        client.patch(f"{BASE}/users/me/preferences", headers=headers, json={"ottProviderIds": []}).status_code
        == 503
    )
    assert client.get(f"{BASE}/users/me/preferences", headers=headers).json()["data"]["preferences"][
        "ottProviderIds"
    ] == [OTT]


def test_delete_busy_and_completed_conversation(api):
    client, headers, _, url = api
    persona = create(client, headers)
    key = str(uuid4())
    accept(headers, persona, key)
    path = f"{BASE}/personas/{persona}/conversation"
    r = client.delete(path, headers=headers)
    assert r.status_code == 409
    assert r.json()["error"]["message"] == "답변 생성 후 다시 시도해 주세요"
    with psycopg.connect(url) as conn:
        conn.execute(
            "UPDATE chat.chat_requests SET status='FAILED',error_code='AI_TIMEOUT',error_message='timeout',completed_at=CURRENT_TIMESTAMP"
        )
        before = conn.execute("SELECT used_count FROM chat.daily_message_usage").fetchone()[0]
    r = client.delete(path, headers=headers)
    assert r.status_code == 204 and r.content == b""
    assert client.get(path, headers=headers).json()["data"]["conversation"] is None
    assert client.delete(path, headers=headers).status_code == 204
    with psycopg.connect(url) as conn:
        assert conn.execute("SELECT count(*) FROM chat.messages").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM chat.chat_requests").fetchone()[0] == 0
        assert (
            conn.execute(
                "SELECT count(*) FROM chat.idempotency_keys WHERE scope_persona_id=%s AND endpoint_key LIKE 'POST /personas/%%/chat-requests'",
                (persona,),
            ).fetchone()[0]
            == 0
        )
        assert conn.execute("SELECT used_count FROM chat.daily_message_usage").fetchone()[0] == before
    assert (
        client.get(f"{BASE}/personas", headers=headers).json()["data"]["customPersona"]["personaId"]
        == persona
    )
    # Reuse the deleted chat key: no replay of a deleted request.
    assert accept(headers, persona, key)["chatRequestId"]


def test_delete_auth_and_foreign(api):
    client, headers, token, _ = api
    persona = create(client, headers)
    path = f"{BASE}/personas/{persona}/conversation"
    assert client.delete(path).status_code == 401
    other = {"Authorization": "Bearer " + token(actor_id=str(uuid4()), sub=str(uuid4()))}
    assert client.delete(path, headers=other).status_code == 404
    assert client.delete(f"{BASE}/personas/{uuid4()}/conversation", headers=headers).status_code == 404


def test_preferences_single_source_and_member_isolation(api):
    client, headers, token, url = api
    persona = create(client, headers)
    claims = jwt.decode(headers["Authorization"].split()[1], options={"verify_signature": False})
    other = {"Authorization": "Bearer " + token(actor_id=str(uuid4()), sub=str(uuid4()))}
    assert client.get(f"{BASE}/users/me/activity", headers=other).status_code == 200
    other_claims = jwt.decode(other["Authorization"].split()[1], options={"verify_signature": False})
    with psycopg.connect(url) as conn:
        conn.execute(
            "UPDATE chat.personas SET definition=jsonb_set(definition,'{preferences,eraIds}',%s::jsonb) WHERE persona_id=%s",
            (json.dumps([ERA]), persona),
        )
        conn.execute(
            "INSERT INTO chat.user_ott_providers(actor_id,user_id,ott_provider_id,is_active) VALUES (%s,%s,%s,true),(%s,%s,%s,false)",
            (claims["actor_id"], claims["sub"], OTT, claims["actor_id"], claims["sub"], str(uuid4())),
        )
        conn.execute(
            "INSERT INTO chat.watch_click_summaries(actor_id,content_id,last_ott_provider_id) VALUES (%s,%s,%s)",
            (other_claims["actor_id"], str(uuid4()), OTT),
        )
    prefs = client.get(f"{BASE}/users/me/preferences", headers=headers).json()["data"]["preferences"]
    assert prefs == {"genreIds": GENRES, "ottProviderIds": [OTT], "eraIds": [ERA]}
    assert client.get(f"{BASE}/users/me/preferences", headers=other).json()["data"]["preferences"] == {
        "genreIds": [],
        "ottProviderIds": [],
        "eraIds": [],
    }
    assert client.get(f"{BASE}/users/me/activity", headers=headers).json()["data"]["watchedCount"] == 0


def test_delete_accept_race_is_serialized(api):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    client, headers, _, url = api
    persona = create(client, headers)
    gate = Barrier(2)

    def submit():
        gate.wait(timeout=5)
        return accept(headers, persona)

    def delete():
        gate.wait(timeout=5)
        return client.delete(f"{BASE}/personas/{persona}/conversation", headers=headers)

    with ThreadPoolExecutor(max_workers=2) as pool:
        job, removal = pool.submit(submit), pool.submit(delete)
        accepted, deleted = job.result(timeout=10), removal.result(timeout=10)
    assert deleted.status_code in (204, 409)
    with psycopg.connect(url) as conn:
        assert (
            conn.execute(
                "SELECT count(*) FROM chat.chat_requests WHERE chat_request_id=%s",
                (accepted["chatRequestId"],),
            ).fetchone()[0]
            == 1
        )
        assert conn.execute("SELECT count(*) FROM chat.conversations").fetchone()[0] == 1
        assert conn.execute("SELECT used_count FROM chat.daily_message_usage").fetchone()[0] == 1


def test_delete_completed_worker_result(api):
    from app import worker
    from tests.rag_fixtures import rag_response

    client, headers, _, url = api
    persona = create(client, headers)
    original = app.state.provider_transport

    def provider(request):
        if request.url.path == "/internal/v1/recommendations":
            return httpx.Response(200, json=rag_response([]))
        return original.handle_request(request)

    app.state.provider_transport = httpx.MockTransport(provider)
    accept(headers, persona)
    assert asyncio.run(worker.run_once(app))
    with psycopg.connect(url) as conn:
        assert conn.execute("SELECT status FROM chat.chat_requests").fetchone()[0] == "COMPLETED"
        assert conn.execute("SELECT count(*) FROM chat.recommendation_runs").fetchone()[0] == 1
    assert client.delete(f"{BASE}/personas/{persona}/conversation", headers=headers).status_code == 204
    assert not asyncio.run(worker.run_once(app))
    with psycopg.connect(url) as conn:
        for table in (
            "conversations",
            "messages",
            "chat_requests",
            "recommendation_runs",
            "recommendation_items",
        ):
            assert conn.execute(f"SELECT count(*) FROM chat.{table}").fetchone()[0] == 0
        assert (
            conn.execute("SELECT count(*) FROM chat.personas WHERE persona_id=%s", (persona,)).fetchone()[0]
            == 1
        )
