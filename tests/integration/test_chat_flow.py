import asyncio
import json
import threading
from uuid import uuid4

import httpx
import jwt
import psycopg
import pytest

from app.config import get_settings
from app.main import app
from app.repositories.database import _engines
from tests.integration.test_persona_api import GENRES, SYSTEM
from tests.rag_fixtures import condition_notice, rag_response

CONTENT = str(uuid4())
OTT = str(uuid4())


@pytest.fixture
def flow(api):
    client, headers, token, url = api
    original = app.state.provider_transport
    calls = []
    result = {
        "responseType": "RECOMMEND",
        "replyText": "추천합니다",
        "recommendations": [{"contentId": CONTENT, "reason": "취향에 맞아요"}],
        "promptVersion": "test",
        "modelVersion": "mock",
    }

    def transport(request):
        if request.url.path == "/internal/v1/dwell-judgments" and "dwellResponse" in result:
            result.setdefault("dwellCalls", []).append(json.loads(request.content))
            return httpx.Response(200, json=result["dwellResponse"])
        if request.url.path == "/internal/v1/recommendations":
            calls.append(json.loads(request.content))
            if "contractResponse" in result:
                return httpx.Response(200, json=result["contractResponse"])
            if "recommendations" not in result:
                return httpx.Response(200, json={})
            items = [{**x, "evidence": ["overview"]} for x in (result["recommendations"] or [])]
            return httpx.Response(
                200,
                json=rag_response(
                    items,
                    kind="OUT_OF_SCOPE" if result["recommendations"] is None else "RECOMMEND",
                    generated=result.get("aiGenerated", True),
                    effective=result.get("effectiveConditions", {}),
                ),
            )
        if request.url.path == "/internal/v1/contents":
            requested_ids = request.url.params.get_list("contentIds")
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "content": {
                                "contentId": content_id,
                                "title": "합성 작품",
                                "runtimeMinutes": 90,
                                "genreIds": GENRES,
                                "description": "test",
                                "isAdult": False,
                            },
                            "watchProviders": [],
                            "externalRating": None,
                        }
                        for content_id in result.get("availableContentIds", [CONTENT])
                        if content_id in requested_ids
                    ]
                },
            )
        if "/watch-links/" in request.url.path:
            return httpx.Response(
                200,
                json={"contentId": CONTENT, "ottProviderId": OTT, "targetUrl": "https://example.com/watch"},
            )
        if request.url.path == "/api/content/v1/catalogs" and "catalogOverrides" in result:
            data = original.handle_request(request).json()
            data["data"].update(result["catalogOverrides"])
            return httpx.Response(200, json=data)
        return original.handle_request(request)

    app.state.provider_transport = httpx.MockTransport(transport)
    original_ai = app.state.ai_transport
    app.state.test_ai_calls = []

    def ai(request):
        payload = json.loads(request.content)
        stage = payload["systemInstruction"]["parts"][0]["text"].splitlines()[0]
        app.state.test_ai_calls.append(payload)
        if stage == "persona-v1":
            return original_ai.handle_request(request)
        raise AssertionError("chat only calls persona AI")

    app.state.ai_transport = httpx.MockTransport(ai)
    stop = threading.Event()

    def worker_loop():
        while not stop.wait(0.02):
            runner = getattr(app.state, "run_worker_once", None)
            if runner:
                asyncio.run(runner(app))

    thread = threading.Thread(target=worker_loop, daemon=True)
    thread.start()
    yield client, headers, token, url, result, calls
    stop.set()
    thread.join(timeout=3)
    app.state.provider_transport = original
    app.state.ai_transport = original_ai


def create_custom(flow):
    client, headers, *_ = flow
    response = client.post(
        "/api/chat/v1/personas",
        headers={**headers, "Idempotency-Key": str(uuid4())},
        json={"genreIds": GENRES},
    )
    assert response.status_code == 201
    return response.json()["data"]["persona"]["personaId"]


def test_genre_checks_catalog_without_holding_db_connection(flow):
    client, headers, _, _, _, _ = flow
    transport = app.state.provider_transport
    catalog_checks = []

    def checked(request):
        if request.url.path == "/api/content/v1/catalogs":
            pool = _engines[asyncio.get_running_loop()].pool
            catalog_checks.append(pool.checkedout())
        return transport.handle_request(request)

    app.state.provider_transport = httpx.MockTransport(checked)
    response = client.post(
        "/api/chat/v1/recommendations",
        json={"personaId": SYSTEM, "genreIds": GENRES, "conditions": {"genreIds": GENRES}},
        headers={**headers, "Idempotency-Key": str(uuid4())},
    )
    assert response.status_code == 201, response.text
    assert len(catalog_checks) >= 2 and set(catalog_checks) == {0}


def test_blocked_genre_request_returns_401_before_catalog_outage(flow):
    client, headers, _, url, _, _ = flow
    create_custom(flow)
    token = headers["Authorization"].removeprefix("Bearer ")
    actor_id = jwt.decode(token, options={"verify_signature": False})["actor_id"]
    with psycopg.connect(url) as conn:
        conn.execute("UPDATE chat.participants SET status='BLOCKED' WHERE actor_id=%s", (actor_id,))

    transport = app.state.provider_transport
    catalog_calls = []

    def unavailable(request):
        if request.url.path == "/api/content/v1/catalogs":
            catalog_calls.append(request)
            return httpx.Response(503)
        return transport.handle_request(request)

    app.state.provider_transport = httpx.MockTransport(unavailable)
    response = client.post(
        "/api/chat/v1/recommendations",
        json={"personaId": SYSTEM, "genreIds": GENRES},
        headers={**headers, "Idempotency-Key": str(uuid4())},
    )
    assert response.status_code == 401, response.text
    assert response.json()["error"]["code"] == "AUTH_UNAUTHORIZED"
    assert not catalog_calls


def test_genre_recommendation(flow):
    client, headers, _, _, _, calls = flow
    response = client.post(
        "/api/chat/v1/recommendations",
        json={"personaId": SYSTEM, "genreIds": GENRES},
        headers={**headers, "Idempotency-Key": str(uuid4())},
    )
    assert response.status_code == 201, "AC-T11-PROTECTED AC-T10-PROTECTED"
    recommendation = response.json()["data"]["recommendation"]
    assert recommendation["shortage"] is True
    assert recommendation["items"][0]["content"]["contentId"] == CONTENT
    assert calls[-1]["targetCount"] == 3
    assert set(calls[-1]["preferences"]) == {"genreIds", "ottProviderIds", "eraIds"}, (
        "RAG-COMPLETE-PREFERENCES"
    )
    quota = client.get("/api/chat/v1/message-quota", headers=headers).json()["data"]
    assert quota["genreRecommendationQuota"]["used"] == 1
    assert quota["chatQuota"]["used"] == 0


def test_custom_sse_and_state_recovery(flow):
    client, headers, *_ = flow
    create_custom(flow)
    response = client.post(
        "/api/chat/v1/conversations/chat-requests",
        json={"conversationId": None, "text": "추천해줘"},
        headers={**headers, "Idempotency-Key": str(uuid4())},
    )
    assert response.status_code == 200, "AC-T15-PROTECTED"
    assert "event: accepted" in response.text
    assert "event: done" in response.text, "AC-T21-PROTECTED"
    assert "event: error" not in response.text
    chunks = [json.loads(x[6:]) for x in response.text.splitlines() if x.startswith("data: ")]
    identity = chunks[0]["chatRequestId"]
    state = client.get(f"/api/chat/v1/chat-requests/{identity}", headers=headers).json()["data"][
        "chatRequest"
    ]
    assert state["status"] == "COMPLETED", "AC-T23-PROTECTED"
    assert state["assistantMessage"]["text"] == "조건에 맞는 작품을 골랐어요. 조건을 조금 넓혀 볼까요?"
    assert state["quotaCharged"] is True, "AC-T23-RECOVERY"


def test_empty_chat_not_charged(flow):
    client, headers, *_ = flow
    create_custom(flow)
    response = client.post(
        "/api/chat/v1/conversations/chat-requests",
        json={"conversationId": None, "text": "  "},
        headers={**headers, "Idempotency-Key": str(uuid4())},
    )
    assert response.status_code == 400, "AC-T05-CHATINPUT"
    assert client.get("/api/chat/v1/message-quota", headers=headers).json()["data"]["chatQuota"]["used"] == 0


def test_provider_failure_keeps_charge(flow):
    client, headers, _, _, result, _ = flow
    create_custom(flow)
    result.pop("recommendations")
    response = client.post(
        "/api/chat/v1/conversations/chat-requests",
        json={"conversationId": None, "text": "추천해줘"},
        headers={**headers, "Idempotency-Key": str(uuid4())},
    )
    assert response.status_code == 200, "AC-T22-PROTECTED"
    assert "event: error" in response.text
    assert "event: done" not in response.text
    assert (
        client.get("/api/chat/v1/message-quota", headers=headers).json()["data"]["chatQuota"]["used"] == 1
    ), "AC-T22-CHARGED"


def test_general_conversation_no_recommendation(flow):
    client, headers, _, _, result, _ = flow
    create_custom(flow)
    result["recommendations"] = None
    result["responseType"] = "CHAT"
    response = client.post(
        "/api/chat/v1/conversations/chat-requests",
        json={"conversationId": None, "text": "안녕"},
        headers={**headers, "Idempotency-Key": str(uuid4())},
    )
    assert response.status_code == 200, "AC-T19-PROTECTED"
    assert "event: done" in response.text
    assert "event: result" not in response.text, "AC-CHAT-ORDINARY"


def test_watch_click(flow):
    client, headers, *_ = flow
    headers = {**headers, "Idempotency-Key": str(uuid4())}
    response = client.post(
        f"/api/chat/v1/contents/{CONTENT}/watch-clicks", json={"ottProviderId": OTT}, headers=headers
    )
    assert response.status_code == 201, "AC-T25-PROTECTED"
    assert response.json()["data"]["watched"] is True, "AC-T25-WATCHED"
    assert (
        client.post(
            f"/api/chat/v1/contents/{CONTENT}/watch-clicks", json={"ottProviderId": OTT}, headers=headers
        ).json()["data"]
        == response.json()["data"]
    )


def test_cleanup_fence(flow):
    client, headers, token, url, *_ = flow
    create_custom(flow)
    import jwt

    claims = jwt.decode(token(), options={"verify_signature": False})
    cleanup_id = str(uuid4())
    path = "/internal/v1/subject-cleanups/" + cleanup_id
    for _ in range(2):
        response = client.put(
            path,
            json={"subjectKind": "MEMBER", "subjectId": claims["sub"], "actorId": claims["actor_id"]},
            headers={"X-Internal-Token": "local-test-token"},
        )
        assert response.status_code == 204, "AC-T26-PROTECTED"
    assert client.get("/api/chat/v1/personas", headers=headers).status_code == 401, "AC-T26-BLOCKED"
    with psycopg.connect(url) as conn:
        assert conn.execute("SELECT count(*) FROM chat.personas WHERE kind='CUSTOM'").fetchone()[0] == 0


def test_preference_edit_preserves_conversation(flow):
    client, headers, *_ = flow
    persona = create_custom(flow)
    response = client.patch(
        f"/api/chat/v1/personas/{persona}",
        json={"preferences": {"genreIds": GENRES[::-1], "ottProviderIds": []}},
        headers=headers,
    )
    assert response.status_code == 200, "AC-T09-PROTECTED"
    assert response.json()["data"]["persona"]["personaId"] == persona
    assert response.json()["data"]["persona"]["preferences"]["genreIds"] == GENRES[::-1], "AC-T09-PREFERENCES"
    response = client.get("/api/chat/v1/conversations", headers=headers)
    assert response.status_code == 200, "AC-T14-PROTECTED"
    assert response.json()["data"]["items"] == []


def test_partial_missing_and_zero(flow):
    client, headers, _, _, result, _ = flow
    result["recommendations"] = [{"contentId": str(uuid4()), "reason": "없음"}]
    response = client.post(
        "/api/chat/v1/recommendations",
        json={"personaId": SYSTEM, "genreIds": GENRES},
        headers={**headers, "Idempotency-Key": str(uuid4())},
    )
    assert response.status_code == 201, "AC-T18-MISSING"
    assert response.json()["data"]["recommendation"]["items"] == [], "AC-T18-PROTECTED"
    assert response.json()["data"]["recommendation"]["shortage"] is True


def test_previous_result_excluded_once(flow):
    client, headers, _, _, result, calls = flow
    body = {"personaId": SYSTEM, "genreIds": GENRES}
    first = client.post(
        "/api/chat/v1/recommendations", json=body, headers={**headers, "Idempotency-Key": str(uuid4())}
    ).json()["data"]["recommendation"]
    second = str(uuid4())
    result["availableContentIds"] = [CONTENT, second]
    result["recommendations"] = [{"contentId": second, "reason": "다른 작품"}]
    response = client.post(
        "/api/chat/v1/recommendations",
        json={**body, "previousRecommendationId": first["recommendationId"]},
        headers={**headers, "Idempotency-Key": str(uuid4())},
    )
    assert response.status_code == 201
    assert calls[-1]["excludedContentIds"] == [CONTENT], "AC-T20-PROTECTED"
    client.post(
        "/api/chat/v1/recommendations", json=body, headers={**headers, "Idempotency-Key": str(uuid4())}
    )
    assert calls[-1]["excludedContentIds"] == [second]


def test_raw_history_is_not_sent_and_conversation_survives_edit(flow):
    client, headers, token, url, _, calls = flow
    persona = create_custom(flow)
    import jwt

    actor = jwt.decode(token(), options={"verify_signature": False})["actor_id"]
    conversation = str(uuid4())
    with psycopg.connect(url) as conn:
        conn.execute(
            "INSERT INTO chat.conversations(conversation_id,actor_id,persona_id,title) VALUES (%s,%s,%s,'test')",
            (conversation, actor, persona),
        )
        for index in range(24):
            conn.execute(
                "INSERT INTO chat.messages(message_id,conversation_id,sequence_no,role,content,status,completed_at) VALUES (%s,%s,%s,'USER',%s,'COMPLETED',CURRENT_TIMESTAMP)",
                (uuid4(), conversation, index + 1, str(index)),
            )
    response = client.post(
        "/api/chat/v1/conversations/chat-requests",
        json={"conversationId": conversation, "text": "current"},
        headers={**headers, "Idempotency-Key": str(uuid4())},
    )
    assert "event: done" in response.text
    assert len(app.state.test_ai_calls) == 1, "RAG-NO-CHAT-AI"
    assert "conversationMessages" not in calls[-1], "RAG-NO-RAW-HISTORY"
    assert calls[-1]["previousInterpretation"] is None
    edited = client.patch(
        f"/api/chat/v1/personas/{persona}",
        json={"preferences": {"genreIds": GENRES[::-1], "ottProviderIds": []}},
        headers=headers,
    )
    assert edited.status_code == 200
    assert (
        client.get(f"/api/chat/v1/conversations/{conversation}", headers=headers).json()["data"][
            "conversation"
        ]["conversationId"]
        == conversation
    ), "AC-T09-PRESERVED"


def test_atomic_last_quota(flow):
    from concurrent.futures import ThreadPoolExecutor
    from datetime import datetime
    from zoneinfo import ZoneInfo

    import jwt

    client, headers, token, url, *_ = flow
    client.get("/api/chat/v1/message-quota", headers=headers)
    actor = jwt.decode(token(), options={"verify_signature": False})["actor_id"]
    with psycopg.connect(url) as conn:
        conn.execute(
            "INSERT INTO chat.daily_message_usage(actor_id,usage_date,usage_kind,daily_limit,used_count) VALUES (%s,%s,'GENRE_RECOMMENDATION',10,9)",
            (actor, datetime.now(ZoneInfo("Asia/Seoul")).date()),
        )

    def submit(_):
        return client.post(
            "/api/chat/v1/recommendations",
            json={"personaId": SYSTEM, "genreIds": GENRES},
            headers={**headers, "Idempotency-Key": str(uuid4())},
        ).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = list(pool.map(submit, range(2)))
    assert sorted(statuses) == [201, 429], "AC-T12-PROTECTED"


def test_guest_expiry_cleanup(flow):
    from app.worker import maintenance

    client, _, token, url, *_ = flow
    headers = {"Authorization": "Bearer " + token("GUEST")}
    assert client.get("/api/chat/v1/personas", headers=headers).status_code == 200
    with psycopg.connect(url) as conn:
        conn.execute(
            "UPDATE chat.participants SET expires_at=CURRENT_TIMESTAMP-interval '1 second' WHERE kind='GUEST'"
        )
    asyncio.run(maintenance())
    with psycopg.connect(url) as conn:
        assert conn.execute("SELECT count(*) FROM chat.participants WHERE kind='GUEST'").fetchone()[0] == 0, (
            "AC-T27-PROTECTED"
        )
    assert client.get("/api/chat/v1/personas", headers=headers).status_code == 401


def test_recovered_lease_does_not_recall_provider(api):
    from app.adapters.auth import actor_from_token
    from app.schemas.chat import ConversationChatInput
    from app.services.chat import accept_chat
    from app.worker import run_once

    client, headers, _, url = api
    response = client.post(
        "/api/chat/v1/personas",
        json={"genreIds": GENRES},
        headers={**headers, "Idempotency-Key": str(uuid4())},
    )
    response.json()["data"]["persona"]["personaId"]
    actor = asyncio.run(actor_from_token(headers["Authorization"]))
    accepted, _ = asyncio.run(
        accept_chat(actor, ConversationChatInput(conversationId=None, text="test"), str(uuid4()))
    )
    with psycopg.connect(url) as conn:
        conn.execute(
            "UPDATE chat.chat_requests SET lease_owner='old',lease_until=CURRENT_TIMESTAMP-interval '1 second' WHERE chat_request_id=%s",
            (accepted["chatRequestId"],),
        )
    asyncio.run(run_once(app))
    state = client.get("/api/chat/v1/chat-requests/" + accepted["chatRequestId"], headers=headers).json()[
        "data"
    ]["chatRequest"]
    assert state["status"] == "FAILED", "AC-T17-PROTECTED"
    assert state["error"]["code"] == "AI_TIMEOUT", "AC-T17-LEASE"


def test_safe_metrics(flow):
    client, headers, *_ = flow
    client.get("/api/chat/v1/message-quota", headers=headers)
    response = client.get("/internal/v1/metrics", headers={"Authorization": "Bearer metrics-test-token"})
    assert response.status_code == 200, "AC-T28-PROTECTED"
    assert "chat_requests_total" in response.text
    assert "Bearer" not in response.text
    assert client.get("/internal/v1/metrics").status_code == 401


def test_history_pagination_and_ownership(flow):
    client, headers, token, *_ = flow
    create_custom(flow)
    response = client.post(
        "/api/chat/v1/conversations/chat-requests",
        json={"conversationId": None, "text": "history"},
        headers={**headers, "Idempotency-Key": str(uuid4())},
    )
    assert "event: done" in response.text
    conversation = client.get("/api/chat/v1/conversations", headers=headers).json()["data"]["items"][0][
        "conversationId"
    ]
    response = client.get(f"/api/chat/v1/conversations/{conversation}/messages?limit=1", headers=headers)
    assert response.status_code == 200, "AC-T14-HISTORY"
    page = response.json()["data"]
    assert page["items"][0]["role"] == "ASSISTANT", "AC-T14-ORDER"
    next_page = client.get(
        f"/api/chat/v1/conversations/{conversation}/messages",
        params={"limit": 1, "cursor": page["nextCursor"]},
        headers=headers,
    ).json()["data"]
    assert next_page["items"][0]["role"] == "USER"
    assert next_page["nextCursor"] is None
    assert (
        client.get(
            f"/api/chat/v1/conversations/{conversation}/messages?cursor=bad", headers=headers
        ).status_code
        == 400
    )
    other = str(uuid4())
    other_headers = {"Authorization": "Bearer " + token(sub=str(uuid4()), actor_id=other)}
    assert (
        client.get(f"/api/chat/v1/conversations/{conversation}/messages", headers=other_headers).status_code
        == 404
    )
    assert (
        client.get("/api/chat/v1/conversations", headers=headers).json()["data"]["items"][0]["conversationId"]
        == conversation
    )


def test_cleanup_while_worker_waits(api):
    import jwt

    from app.adapters.auth import actor_from_token
    from app.schemas.chat import ConversationChatInput
    from app.services.chat import accept_chat
    from app.worker import run_once

    client, headers, token, url = api
    client.post(
        "/api/chat/v1/personas",
        json={"genreIds": GENRES},
        headers={**headers, "Idempotency-Key": str(uuid4())},
    ).json()["data"]["persona"]["personaId"]
    actor = asyncio.run(actor_from_token(headers["Authorization"]))
    asyncio.run(accept_chat(actor, ConversationChatInput(conversationId=None, text="pending"), str(uuid4())))
    entered, released = threading.Event(), threading.Event()
    original = app.state.provider_transport

    def delayed(request):
        if request.url.path == "/internal/v1/recommendations":
            entered.set()
            if not released.wait(3):
                raise RuntimeError("test synchronization timeout")
            return httpx.Response(200, json=rag_response(kind="OUT_OF_SCOPE"))
        return original.handle_request(request)

    app.state.provider_transport = httpx.MockTransport(delayed)
    thread = threading.Thread(target=lambda: asyncio.run(run_once(app)))
    thread.start()
    try:
        assert entered.wait(2)
        user = jwt.decode(token(), options={"verify_signature": False})["sub"]
        assert (
            client.put(
                "/internal/v1/subject-cleanups/" + str(uuid4()),
                json={"subjectKind": "MEMBER", "subjectId": user, "actorId": actor.actor_id},
                headers={"X-Internal-Token": "local-test-token"},
            ).status_code
            == 204
        )
    finally:
        released.set()
        thread.join(timeout=4)
        app.state.provider_transport = original
    assert not thread.is_alive()
    with psycopg.connect(url) as conn:
        assert conn.execute("SELECT count(*) FROM chat.messages").fetchone()[0] == 0, "AC-T26-LATEWRITE"
        assert conn.execute("SELECT count(*) FROM chat.participants").fetchone()[0] == 0, (
            "AC-CLEANUP-LATEACTOR"
        )


def test_provider_outage_is_not_zero(flow):
    client, headers, *_ = flow
    original = app.state.provider_transport

    def outage(request):
        if request.url.path == "/internal/v1/contents":
            return httpx.Response(503)
        return original.handle_request(request)

    app.state.provider_transport = httpx.MockTransport(outage)
    try:
        response = client.post(
            "/api/chat/v1/recommendations",
            json={"personaId": SYSTEM, "genreIds": GENRES},
            headers={**headers, "Idempotency-Key": str(uuid4())},
        )
        assert response.status_code == 503, "AC-T18-OUTAGE"
        assert (
            client.get("/api/chat/v1/message-quota", headers=headers).json()["data"][
                "genreRecommendationQuota"
            ]["used"]
            == 1
        )
    finally:
        app.state.provider_transport = original


def test_kst_midnight_uses_distinct_date(flow):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from app.adapters.auth import actor_from_token
    from app.repositories.actors import ensure_actor
    from app.repositories.database import database
    from app.services.usage import charge

    client, headers, _, url, *_ = flow
    actor = asyncio.run(actor_from_token(headers["Authorization"]))

    async def consume():
        async with database() as conn:
            await ensure_actor(conn, actor)
            dates = []
            for value in (
                datetime(2026, 1, 1, 23, 59, 59, tzinfo=ZoneInfo("Asia/Seoul")),
                datetime(2026, 1, 2, 0, 0, tzinfo=ZoneInfo("Asia/Seoul")),
            ):
                dates.append(await charge(conn, actor, "CHAT", now=value))
            return dates

    dates = asyncio.run(consume())
    assert dates[0] != dates[1], "AC-T12-KSTDATE"


def test_key_payload_conflict_chat(flow):
    client, headers, *_ = flow
    create_custom(flow)
    headers = {**headers, "Idempotency-Key": str(uuid4())}
    path = "/api/chat/v1/conversations/chat-requests"
    response = client.post(path, json={"conversationId": None, "text": "first"}, headers=headers)
    assert "event: done" in response.text
    replay = client.post(path, json={"conversationId": None, "text": "first"}, headers=headers)
    assert replay.status_code == 200, "AC-T13-REPLAY"
    assert replay.json()["data"]["chatRequest"]["status"] == "COMPLETED"
    conflict = client.post(path, json={"conversationId": None, "text": "different"}, headers=headers)
    assert conflict.status_code == 409, "AC-T13-PROTECTED"
    assert client.get("/api/chat/v1/message-quota", headers=headers).json()["data"]["chatQuota"]["used"] == 1


def test_genre_two_is_rejected(flow):
    client, headers, *_ = flow
    response = client.post(
        "/api/chat/v1/recommendations",
        json={"personaId": SYSTEM, "genreIds": GENRES[:2]},
        headers={**headers, "Idempotency-Key": str(uuid4())},
    )
    assert response.status_code == 400, "AC-T11-MINIMUM"


def test_documented_api_paths(flow):
    client, headers, *_ = flow
    response = client.get("/api/chat/v1/conversations", headers=headers)
    assert response.status_code == 200, "AC-T29-PROTECTED"
    paths = client.get("/openapi.json").json()["paths"]
    assert "/api/chat/v1/conversations/chat-requests" in paths
    assert "/api/chat/v1/users/me/activity" in paths


def test_zero_recommendation_is_a_result(flow):
    client, headers, _, _, result, _ = flow
    create_custom(flow)
    result["recommendations"] = []
    response = client.post(
        "/api/chat/v1/conversations/chat-requests",
        json={"conversationId": None, "text": "zero"},
        headers={**headers, "Idempotency-Key": str(uuid4())},
    )
    assert "event: result" in response.text, "AC-T19-ZERO"
    assert "event: done" in response.text


def test_text_length_boundary(flow):
    client, headers, *_ = flow
    create_custom(flow)
    path = "/api/chat/v1/conversations/chat-requests"
    response = client.post(
        path,
        json={"conversationId": None, "text": "가" * 2000},
        headers={**headers, "Idempotency-Key": str(uuid4())},
    )
    assert response.status_code == 200, "AC-T15-LENGTH"
    assert "event: done" in response.text
    response = client.post(
        path,
        json={"conversationId": None, "text": "가" * 2001},
        headers={**headers, "Idempotency-Key": str(uuid4())},
    )
    assert response.status_code == 400


def test_recent_conversation_order(flow):
    import jwt

    client, headers, token, url, *_ = flow
    persona = create_custom(flow)
    actor = jwt.decode(token(), options={"verify_signature": False})["actor_id"]
    old = "00000000-0000-7000-8000-000000000099"
    newer = "ffffffff-ffff-7fff-8fff-ffffffffffff"
    with psycopg.connect(url) as conn:
        conn.execute(
            "INSERT INTO chat.conversations(conversation_id,actor_id,persona_id,title,updated_at) VALUES (%s,%s,%s,'test',CURRENT_TIMESTAMP)",
            (old, actor, persona),
        )
        conn.execute(
            "INSERT INTO chat.conversations(conversation_id,actor_id,persona_id,title,updated_at) VALUES (%s,%s,%s,'test',CURRENT_TIMESTAMP-interval '1 day')",
            (newer, actor, SYSTEM),
        )
    response = client.get("/api/chat/v1/conversations?limit=1", headers=headers)
    assert response.status_code == 200
    assert response.json()["data"]["items"][0]["conversationId"] == old, "AC-T14-RECENT"
    cursor = response.json()["data"]["nextCursor"]
    page = client.get("/api/chat/v1/conversations", params={"cursor": cursor, "limit": 1}, headers=headers)
    assert page.json()["data"]["items"][0]["conversationId"] == newer


def send_chat(flow, persona, query):
    client, headers, *_ = flow
    existing = client.get("/api/chat/v1/conversations", headers=headers).json()["data"]["items"]
    conversation = next((item["conversationId"] for item in existing if item["personaId"] == persona), None)
    response = client.post(
        "/api/chat/v1/conversations/chat-requests",
        json={"conversationId": conversation, "text": query},
        headers={**headers, "Idempotency-Key": str(uuid4())},
    )
    chunks = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    state = client.get(f"/api/chat/v1/chat-requests/{chunks[0]['chatRequestId']}", headers=headers).json()[
        "data"
    ]["chatRequest"]
    return response, state


def test_country_and_language_exclusions_are_restored_in_next_turn(flow):
    _, _, _, _, result, calls = flow
    persona = create_custom(flow)
    response = rag_response()
    interpretation = response["interpretation"]
    interpretation["filters"] = {"countries": ["KR"], "countriesNone": ["JP"], "languagesNone": ["ja"]}
    interpretation["conditionSources"] = {
        "filters.countries": "CURRENT_TEXT",
        "filters.countriesNone": "CURRENT_TEXT",
        "filters.languagesNone": "CURRENT_TEXT",
    }
    result["contractResponse"] = response
    _, state = send_chat(flow, persona, "한국 영화로, 일본 작품과 일본어 작품은 빼줘")
    assert state["status"] == "COMPLETED"
    assert calls[-1]["previousInterpretation"] is None

    result["contractResponse"] = rag_response()
    _, state = send_chat(flow, persona, "좀 더 짧은 걸로")
    assert state["status"] == "COMPLETED"
    assert calls[-1]["previousInterpretation"] == interpretation


def test_condition_notice_persists_without_cards(flow):
    _, _, _, url, result, _ = flow
    persona = create_custom(flow)
    notice = condition_notice()
    result["contractResponse"] = notice
    response, state = send_chat(flow, persona, "작품 빼줘")
    assert "event: delta" in response.text and "event: done" in response.text, "AC-T3-NOTICE-STORED"
    assert "event: result" not in response.text, "AC-T3-NOTICE-STORED"
    assert state["status"] == "COMPLETED", "AC-T3-NOTICE-STORED"
    assert "작품 제목으로 제외할 수 없어요" in state["assistantMessage"]["text"], "AC-T3-NOTICE-STORED"
    with psycopg.connect(url) as conn:
        versions = conn.execute(
            "SELECT payload->'executionVersions' FROM chat.messages WHERE role='ASSISTANT'"
        ).fetchone()[0]
        assert conn.execute("SELECT count(*) FROM chat.recommendation_runs").fetchone()[0] == 0, (
            "AC-T3-NOTICE-STORED"
        )
    assert versions["messageCode"] == notice["messageCode"], "AC-T3-NOTICE-STORED"
    assert versions["interpretation"] == notice["interpretation"], "AC-T3-NOTICE-STORED"


def test_condition_notice_followup_restores_context(flow):
    _, _, _, _, result, calls = flow
    persona = create_custom(flow)
    send_chat(flow, persona, "추천해줘")
    notice = condition_notice(filters={"excludeTitles": ["작품"], "genresAny": [18]})
    result["contractResponse"] = notice
    send_chat(flow, persona, "작품 빼줘")
    for query in ("응", "다른 3편 추천해 줘"):
        response, _ = send_chat(flow, persona, query)
        assert "event: done" in response.text, "AC-T4-NOTICE-RESTORE"
        assert calls[-1]["previousInterpretation"] == notice["interpretation"], "AC-T4-NOTICE-RESTORE"
        assert calls[-1]["query"] == query and calls[-1]["excludedContentIds"] == [CONTENT], (
            "AC-T4-NOTICE-RESTORE"
        )
    result["contractResponse"] = rag_response()
    query = "제목으로 제외하는 조건은 빼줘"
    _, state = send_chat(flow, persona, query)
    assert state["assistantMessage"]["text"].startswith("조건에 맞는 작품을 찾지 못했어요."), (
        "AC-T4-NOTICE-RESTORE"
    )
    assert calls[-1]["previousInterpretation"] == notice["interpretation"], "AC-T4-NOTICE-RESTORE"
    assert calls[-1]["query"] == query and calls[-1]["excludedContentIds"] == [CONTENT], (
        "AC-T4-NOTICE-RESTORE"
    )


@pytest.mark.parametrize(
    ("code", "filters", "text"),
    [
        ("EPISODE_TARGET_UNSUPPORTED", {"scopeNote": "episode"}, "회차 조건을 빼고"),
        ("REFERENCE_TITLE_UNSUPPORTED", {"referenceTitles": ["작품"]}, "비슷한 작품을 찾는 조건을 빼고"),
    ],
)
def test_updated_notice_text_is_streamed_and_stored(flow, code, filters, text):
    _, _, _, _, result, _ = flow
    persona = create_custom(flow)
    result["contractResponse"] = condition_notice(code, filters=filters)
    response, state = send_chat(flow, persona, "추천해 줘")
    assert text in response.text
    assert text in state["assistantMessage"]["text"]


def test_notice_code_requires_latest_matching_response(flow, monkeypatch):
    from app.config import get_settings

    _, _, _, _, result, calls = flow
    persona = create_custom(flow)
    result["contractResponse"] = condition_notice()
    send_chat(flow, persona, "작품 빼줘")
    send_chat(flow, persona, "다시 추천해 줘")
    assert "previousConditionNoticeCode" not in calls[-1]
    monkeypatch.setattr(get_settings(), "chat_recommend_notice_context_enabled", True)
    result["contractResponse"] = rag_response(kind="OUT_OF_SCOPE")
    send_chat(flow, persona, "날씨")
    assert calls[-1]["previousConditionNoticeCode"] == "EXCLUDE_TITLE_UNSUPPORTED"
    result["contractResponse"] = rag_response()
    send_chat(flow, persona, "다시 추천해 줘")
    assert "previousConditionNoticeCode" not in calls[-1]


def test_unapplied_notice_preserves_state_and_requires_flag(flow, monkeypatch):
    from app.config import get_settings

    _, _, _, _, result, calls = flow
    persona = create_custom(flow)
    valid = condition_notice()
    result["contractResponse"] = valid
    send_chat(flow, persona, "작품 빼줘")
    result["contractResponse"] = {**valid, "messageCode": "CONDITION_LIMIT_EXCEEDED"}
    response, state = send_chat(flow, persona, "조건을 더해줘")
    assert "event: done" in response.text
    assert "이번 요청을 적용하지 못했어요" in state["assistantMessage"]["text"]
    result["contractResponse"] = {**valid, "messageCode": "CONDITION_TARGET_UNSPECIFIED"}
    _, state = send_chat(flow, persona, "응")
    assert state["status"] == "FAILED"
    assert "previousChangeNotApplied" not in calls[-1]
    monkeypatch.setattr(get_settings(), "chat_recommend_notice_context_enabled", True)
    _, state = send_chat(flow, persona, "응")
    assert state["status"] == "COMPLETED"
    assert calls[-1]["previousChangeNotApplied"] is True
    assert calls[-1]["previousInterpretation"] == valid["interpretation"]
    assert "previousConditionNoticeCode" not in calls[-1]
    assert "구체적으로 알려 주세요" in state["assistantMessage"]["text"]


@pytest.mark.parametrize("genre_count", [0, 2])
def test_final_genre_override_rejected_before_charge(flow, genre_count):
    client, headers, _, _, _, calls = flow
    response = client.post(
        "/api/chat/v1/recommendations",
        json={"personaId": SYSTEM, "genreIds": GENRES, "finalOverrides": {"genreIds": GENRES[:genre_count]}},
        headers={**headers, "Idempotency-Key": str(uuid4())},
    )
    assert response.status_code == 400, "AC-FINAL-GENRE-MINIMUM"
    assert response.json()["error"]["code"] == "COMMON_INVALID_INPUT"
    assert not calls
    quota = client.get("/api/chat/v1/message-quota", headers=headers).json()["data"]
    assert quota["genreRecommendationQuota"]["used"] == 0


def test_missing_final_genre_override_preserves_selection(flow):
    client, headers, _, _, _, calls = flow
    response = client.post(
        "/api/chat/v1/recommendations",
        json={"personaId": SYSTEM, "genreIds": GENRES, "finalOverrides": {"excludeWatched": False}},
        headers={**headers, "Idempotency-Key": str(uuid4())},
    )
    assert response.status_code == 201
    assert calls[-1]["conditions"]["genreIds"] == GENRES
    assert "genreIds" not in calls[-1]["finalOverrides"]


@pytest.fixture
def notice_flag():
    settings = get_settings()
    original = settings.chat_recommend_notice_context_enabled
    settings.chat_recommend_notice_context_enabled = True
    yield settings
    settings.chat_recommend_notice_context_enabled = original


@pytest.mark.parametrize(
    ("code", "filters", "copy"),
    [
        ("EXCLUDE_TITLE_UNSUPPORTED", {"excludeTitles": ["작품"]}, "작품 제목으로 제외할 수 없어요"),
        ("REFERENCE_TITLE_UNSUPPORTED", {"referenceTitles": ["작품"]}, "비슷한 작품을 찾는 조건을 빼고"),
        ("EPISODE_TARGET_UNSUPPORTED", {"scopeNote": "episode"}, "회차 조건을 빼고"),
        ("TV_RUNTIME_UNSUPPORTED", {"media": "tv", "runtimeMin": 60}, "시간 조건을 빼고"),
        ("CONDITION_LIMIT_EXCEEDED", {}, "이번 요청을 적용하지 못했어요"),
        ("CONDITION_TARGET_UNSPECIFIED", {}, "줄이거나 빼려는 조건을 구체적으로 알려 주세요"),
    ],
)
def test_all_notice_codes_persist_without_cards(flow, notice_flag, code, filters, copy):
    _, _, _, url, result, calls = flow
    persona = create_custom(flow)
    send_chat(flow, persona, "추천해줘")
    notice = condition_notice(code, filters=filters)
    if code in {"CONDITION_LIMIT_EXCEEDED", "CONDITION_TARGET_UNSPECIFIED"}:
        notice["interpretation"] = rag_response()["interpretation"]
    if code == "CONDITION_TARGET_UNSPECIFIED":
        limit = condition_notice("CONDITION_LIMIT_EXCEEDED", filters={})
        limit["interpretation"] = notice["interpretation"]
        result["contractResponse"] = limit
        send_chat(flow, persona, "조건 추가")
    result["contractResponse"] = notice
    response, state = send_chat(flow, persona, "후속 요청")
    signature = "CHAT-NOTICE-PERSISTED-CODE"
    assert state["status"] == "COMPLETED" and copy in state["assistantMessage"]["text"], signature
    assert "event: done" in response.text and "event: result" not in response.text, signature
    with psycopg.connect(url) as conn:
        versions = conn.execute(
            "SELECT payload->'executionVersions' FROM chat.messages WHERE role='ASSISTANT' "
            "ORDER BY sequence_no DESC LIMIT 1"
        ).fetchone()[0]
    assert versions["messageCode"] == code and versions["interpretation"] == notice["interpretation"], (
        signature
    )
    assert calls[-1]["excludedContentIds"] == [CONTENT], signature


@pytest.mark.parametrize("code", ["REFERENCE_TITLE_UNSUPPORTED", "TV_RUNTIME_UNSUPPORTED"])
def test_title_transition_notice_is_restored_with_received_code(flow, notice_flag, code):
    _, _, _, _, result, calls = flow
    persona = create_custom(flow)
    filters = {"referenceTitles": ["기준 작품"], "media": "tv", "runtimeMax": 40}
    notice = condition_notice(code, filters=filters)
    result["contractResponse"] = notice

    response, state = send_chat(flow, persona, "기준 작품과 비슷한 40분 이하 TV 추천")
    assert state["status"] == "COMPLETED"
    assert "event: done" in response.text and "event: result" not in response.text
    assert ("시간 조건을 빼고" if code == "TV_RUNTIME_UNSUPPORTED" else "비슷한 작품") in (
        state["assistantMessage"]["text"]
    )

    result["contractResponse"] = rag_response()
    _, follow_up = send_chat(flow, persona, "그 조건은 빼줘")
    assert follow_up["status"] == "COMPLETED"
    assert calls[-1]["previousInterpretation"] == notice["interpretation"]
    assert calls[-1]["previousConditionNoticeCode"] == code


@pytest.mark.parametrize(
    "later_response",
    [None, "OUT_OF_SCOPE", "CLARIFY", "RECOMMEND", "LEGACY_NOTICE", "CODELESS", "FAILED", "GENRE"],
)
def test_notice_context_requires_same_completed_row(flow, notice_flag, later_response):
    client, headers, _, url, result, calls = flow
    persona = create_custom(flow)
    notice = condition_notice()
    result["contractResponse"] = notice
    send_chat(flow, persona, "제목으로 제외")
    if later_response == "LEGACY_NOTICE":
        result["contractResponse"] = condition_notice(
            "REFERENCE_TITLE_UNSUPPORTED", filters={"referenceTitles": ["기준 작품"]}
        )
        send_chat(flow, persona, "다른 조건")
        with psycopg.connect(url) as conn:
            conn.execute(
                "UPDATE chat.messages SET payload=payload #- '{executionVersions,interpretation}' "
                "WHERE payload->'executionVersions'->>'messageCode'='REFERENCE_TITLE_UNSUPPORTED'"
            )
    elif later_response == "CODELESS":
        with psycopg.connect(url) as conn:
            conn.execute("UPDATE chat.messages SET payload=payload #- '{executionVersions,messageCode}'")
    elif later_response == "FAILED":
        result["contractResponse"] = {}
        _, failed = send_chat(flow, persona, "실패하는 요청")
        assert failed["status"] == "FAILED", "CHAT-NOTICE-SAME-COMPLETED-ROW"
    elif later_response not in {None, "GENRE"}:
        result["contractResponse"] = rag_response(kind=later_response)
        send_chat(flow, persona, "다른 질문")
    result["contractResponse"] = rag_response()
    signature = "CHAT-NOTICE-SAME-COMPLETED-ROW"
    if later_response == "GENRE":
        response = client.post(
            "/api/chat/v1/recommendations",
            json={"personaId": persona, "genreIds": GENRES},
            headers={**headers, "Idempotency-Key": str(uuid4())},
        )
        assert response.status_code == 201 and calls[-1]["requestKind"] == "GENRE", signature
        assert calls[-1]["previousInterpretation"] is None, signature
        assert not {"previousConditionNoticeCode", "previousChangeNotApplied"} & calls[-1].keys(), signature
        return
    send_chat(flow, persona, "그 조건은 빼줘")
    if later_response in {None, "FAILED"}:
        assert calls[-1]["previousConditionNoticeCode"] == notice["messageCode"], signature
    else:
        assert "previousConditionNoticeCode" not in calls[-1], signature
    if later_response in {None, "OUT_OF_SCOPE", "LEGACY_NOTICE", "CODELESS", "FAILED"}:
        assert calls[-1]["previousInterpretation"] == notice["interpretation"], signature


@pytest.mark.parametrize("code", ["CONDITION_LIMIT_EXCEEDED", "CONDITION_TARGET_UNSPECIFIED"])
@pytest.mark.parametrize("prior", ["recommend", "clarify", "missing"])
def test_change_notice_restores_applied_row(flow, notice_flag, code, prior):
    _, _, _, url, result, calls = flow
    persona = create_custom(flow)
    original = condition_notice()
    result["contractResponse"] = original
    send_chat(flow, persona, "제목으로 제외")
    limit = condition_notice("CONDITION_LIMIT_EXCEEDED")
    result["contractResponse"] = limit
    send_chat(flow, persona, "조건을 더 추가")
    if code == "CONDITION_TARGET_UNSPECIFIED":
        result["contractResponse"] = condition_notice(code)
        send_chat(flow, persona, "응")
    # A distinctive persisted value makes row selection observable even though valid notices echo the prior state.
    with psycopg.connect(url) as conn:
        conn.execute(
            "UPDATE chat.messages SET payload=jsonb_set(payload, "
            "'{executionVersions,interpretation,semanticQuery}', to_jsonb('보류된 상태'::text)) "
            "WHERE payload->'executionVersions'->>'messageCode'=%s",
            (code,),
        )
        if prior == "clarify":
            clarified = rag_response(kind="CLARIFY")
            conn.execute(
                "UPDATE chat.messages SET payload=jsonb_set(jsonb_set(payload, "
                "'{executionVersions,responseType}', '\"CLARIFY\"'::jsonb), "
                "'{executionVersions,interpretation}', %s::jsonb) "
                "WHERE payload->'executionVersions'->>'messageCode'='EXCLUDE_TITLE_UNSUPPORTED'",
                (json.dumps(clarified["interpretation"]),),
            )
        elif prior == "missing":
            conn.execute(
                "UPDATE chat.messages SET payload=payload #- '{executionVersions,interpretation}' "
                "WHERE payload->'executionVersions'->>'messageCode'='EXCLUDE_TITLE_UNSUPPORTED'"
            )
    result["contractResponse"] = rag_response()
    send_chat(flow, persona, "후속 요청")
    signature = "CHAT-RESTORES-APPLIED-ROW"
    if prior == "recommend":
        assert calls[-1]["previousInterpretation"] == original["interpretation"], signature
        assert calls[-1]["previousChangeNotApplied"] is True, signature
    else:
        expected = rag_response(kind="CLARIFY")["interpretation"] if prior == "clarify" else None
        assert calls[-1]["previousInterpretation"] == expected, signature
        assert "previousChangeNotApplied" not in calls[-1], signature
    assert "previousConditionNoticeCode" not in calls[-1], signature


def test_worker_notice_context_respects_send_flag(flow, notice_flag):
    _, _, _, _, result, calls = flow
    persona = create_custom(flow)
    result["contractResponse"] = condition_notice()
    send_chat(flow, persona, "제목으로 제외")
    signature = "CHAT-WORKER-NOTICE-SEND-FLAG"
    assert "previousConditionNoticeCode" not in calls[-1], signature
    send_chat(flow, persona, "응")
    assert calls[-1]["previousConditionNoticeCode"] == "EXCLUDE_TITLE_UNSUPPORTED", signature
    notice_flag.chat_recommend_notice_context_enabled = False
    send_chat(flow, persona, "응")
    assert "previousConditionNoticeCode" not in calls[-1], signature


def test_recommendation_watch_claim_requires_owned_completed_item_and_valid_link(flow):
    client, headers, token, url, *_ = flow
    claims = jwt.decode(token(), options={"verify_signature": False})
    other = token(sub=str(uuid4()), actor_id=str(uuid4()))
    guest_id = str(uuid4())
    guest = token(kind="GUEST", sub=guest_id, actor_id=guest_id)
    internal = {"X-Internal-Token": "local-test-token"}
    actor = claims["actor_id"]
    path = f"/api/chat/v1/contents/{CONTENT}/watch-clicks"
    eligibility_path = f"/internal/v1/actors/{actor}/contents/{CONTENT}/rating-eligibility"

    def watch(body, auth=headers, key=None, target=path):
        return client.post(target, json=body, headers={**auth, "Idempotency-Key": key or str(uuid4())})

    generic = {"ottProviderId": OTT}
    legacy_key = str(uuid4())
    original = watch(generic, key=legacy_key)
    assert original.status_code == 201
    assert client.get(eligibility_path, headers=internal).json() == {"eligible": False}

    recommendation = client.post(
        "/api/chat/v1/recommendations",
        json={"personaId": SYSTEM, "genreIds": GENRES},
        headers={**headers, "Idempotency-Key": str(uuid4())},
    )
    assert recommendation.status_code == 201, recommendation.text
    run = recommendation.json()["data"]["recommendation"]["recommendationId"]
    sourced = {**generic, "recommendationRunId": run}
    assert watch(sourced, key=legacy_key).status_code == 409
    assert watch({**sourced, "recommendationRunId": None}).status_code == 400
    assert watch(sourced, {"Authorization": f"Bearer {guest}"}).status_code == 403
    for rejected in (
        watch(sourced, {"Authorization": f"Bearer {other}"}),
        watch(sourced, target=f"/api/chat/v1/contents/{uuid4()}/watch-clicks"),
        watch({**sourced, "recommendationRunId": str(uuid4())}),
    ):
        assert rejected.status_code == 404
        assert rejected.json()["error"]["code"] == "CHAT_RECOMMENDATION_NOT_FOUND"
    assert watch({**sourced, "ottProviderId": str(uuid4())}).status_code == 503
    assert client.get(eligibility_path, headers=internal).json() == {"eligible": False}
    with psycopg.connect(url) as conn:
        assert conn.execute(
            "SELECT count(*) FROM chat.watch_click_summaries WHERE actor_id=%s", (actor,)
        ).fetchone() == (1,)

    key = str(uuid4())
    accepted = watch(sourced, key=key)
    assert accepted.status_code == 201, accepted.text
    assert watch(sourced, key=key).json()["data"] == accepted.json()["data"]
    assert watch(generic, key=legacy_key).json()["data"] == original.json()["data"]
    assert client.get(eligibility_path, headers=internal).json() == {"eligible": True}
    with psycopg.connect(url) as conn:
        proof = conn.execute(
            "SELECT first_clicked_at FROM chat.recommendation_watch_clicks WHERE actor_id=%s", (actor,)
        ).fetchone()
    assert watch(sourced).status_code == 201
    assert watch(generic).status_code == 201
    with psycopg.connect(url) as conn:
        assert conn.execute(
            "SELECT first_clicked_at FROM chat.recommendation_watch_clicks WHERE actor_id=%s", (actor,)
        ).fetchall() == [proof]
        conn.execute("DELETE FROM chat.recommendation_runs WHERE run_id=%s", (run,))
    assert watch(sourced, key=key).status_code == 201
    assert client.get(eligibility_path, headers=internal).json() == {"eligible": True}

    cleanup = client.put(
        f"/internal/v1/subject-cleanups/{uuid4()}",
        json={"subjectKind": "MEMBER", "subjectId": claims["sub"], "actorId": actor},
        headers=internal,
    )
    assert cleanup.status_code == 204
    assert client.get(eligibility_path, headers=internal).json() == {"eligible": False}
    assert client.get(f"/internal/v1/actors/{actor}/rating-eligible-contents", headers=internal).json() == {
        "items": [],
        "nextCursor": None,
    }


def test_rating_candidate_cursor_uses_timestamp_uuid_and_member_scope(api):
    client, headers, token, url = api
    actor = jwt.decode(token(), options={"verify_signature": False})["actor_id"]
    assert client.get("/api/chat/v1/personas", headers=headers).status_code == 200
    other = str(uuid4())
    guest = str(uuid4())
    internal = {"X-Internal-Token": "local-test-token"}
    path = f"/internal/v1/actors/{actor}/rating-eligible-contents"
    ids = sorted(str(uuid4()) for _ in range(22))
    recent = ids[-1]
    with psycopg.connect(url) as conn, conn.cursor() as cursor:
        cursor.execute(
            "INSERT INTO chat.participants(actor_id, kind, expires_at) VALUES (%s, 'GUEST', now() + interval '1 day')",
            (guest,),
        )
        cursor.executemany(
            "INSERT INTO chat.recommendation_watch_clicks(actor_id, content_id, first_clicked_at) "
            "VALUES (%s, %s, %s)",
            [(actor, content_id, "2026-01-01T00:00:00Z") for content_id in ids[:-1]]
            + [(actor, recent, "2026-01-02T00:00:00Z"), (guest, recent, "2026-01-02T00:00:00Z")],
        )
    assert client.get(path).status_code == 401
    assert client.get(f"/internal/v1/actors/{actor}/contents/{recent}/rating-eligibility").status_code == 401
    assert (
        client.get(
            f"/internal/v1/actors/invalid/contents/{recent}/rating-eligibility", headers=internal
        ).status_code
        == 400
    )
    assert client.get(
        f"/internal/v1/actors/{guest}/contents/{recent}/rating-eligibility", headers=internal
    ).json() == {"eligible": False}
    first = client.get(path, headers=internal).json()
    assert [item["contentId"] for item in first["items"]] == [recent, *ids[:19]]
    cursor = first["nextCursor"]
    assert cursor and "=" not in cursor
    for malformed in ("", cursor + "=", "not+a+cursor"):
        response = client.get(path, headers=internal, params={"cursor": malformed})
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "COMMON_INVALID_INPUT"
    assert (
        client.get(
            f"/internal/v1/actors/{other}/rating-eligible-contents",
            headers=internal,
            params={"cursor": cursor},
        ).status_code
        == 400
    )
    with psycopg.connect(url) as conn:
        conn.execute(
            "DELETE FROM chat.recommendation_watch_clicks WHERE actor_id=%s AND content_id=%s",
            (actor, ids[18]),
        )
    second = client.get(path, headers=internal, params={"cursor": cursor}).json()
    assert [item["contentId"] for item in second["items"]] == ids[19:21]
    assert second["nextCursor"] is None


@pytest.mark.parametrize("status", [None, 204, 503])
def test_preference_events_follow_commit_and_preserve_public_success(flow, monkeypatch, caplog, status):
    client, headers, token, url, *_ = flow
    monkeypatch.setattr(get_settings(), "chat_preference_events_enabled", status is not None)
    calls = []
    original = app.state.provider_transport

    def transport(request):
        if not request.url.path.endswith("/preference-events"):
            return original.handle_request(request)
        event = json.loads(request.content)
        user = jwt.decode(token(), options={"verify_signature": False})["sub"]
        assert request.url.path == f"/internal/v1/users/{user}/preference-events"
        with psycopg.connect(url) as conn:
            if event["action"] == "WATCH_CLICK":
                saved = conn.execute(
                    "SELECT k.idempotency_id, w.last_clicked_at FROM chat.idempotency_keys k "
                    "JOIN chat.watch_click_summaries w USING (actor_id) WHERE w.content_id=%s",
                    (CONTENT,),
                ).fetchone()
                assert event["eventId"] == str(saved[0])
                recorded = saved[1]
            else:
                recorded, expiry = conn.execute(
                    "SELECT created_at, expires_at FROM chat.ignored_contents WHERE user_id=%s AND content_id=%s",
                    (user, CONTENT),
                ).fetchone()
                assert expiry > recorded
            assert event["occurredAt"] == recorded.isoformat().replace("+00:00", "Z")
        calls.append(event)
        return httpx.Response(status)

    app.state.provider_transport = httpx.MockTransport(transport)
    path = f"/api/chat/v1/contents/{CONTENT}/watch-clicks"
    watch_headers = {**headers, "Idempotency-Key": str(uuid4())}
    for _ in range(2):
        assert client.post(path, json={"ottProviderId": OTT}, headers=watch_headers).status_code == 201
    ignore_path = f"/api/chat/v1/users/me/ignored-contents/{CONTENT}"
    for _ in range(2):
        response = client.put(ignore_path, headers=headers)
        assert response.status_code == 200
        assert response.json()["data"] == {"contentId": CONTENT, "ignored": True}
    guest = str(uuid4())
    assert (
        client.put(
            ignore_path, headers={"Authorization": "Bearer " + token(kind="GUEST", sub=guest, actor_id=guest)}
        ).status_code
        == 403
    )
    if status is None:
        assert not calls
        with psycopg.connect(url) as conn:
            assert conn.execute("SELECT count(*) FROM chat.ignored_contents").fetchone() == (1,)
        return
    assert [(event["action"], event["screen"]) for event in calls] == [
        ("WATCH_CLICK", "CONTENT_DETAIL"),
        ("NOT_INTERESTED", "RECOMMENDATION"),
        ("NOT_INTERESTED", "RECOMMENDATION"),
    ]
    assert len({event["eventId"] for event in calls}) == 3
    assert ("Preference event delivery failed" in caplog.text) == (status == 503)


def test_stream_reports_pool_timeout_after_acceptance(flow, monkeypatch):
    from sqlalchemy.exc import TimeoutError as PoolTimeoutError

    from app.api import chat_routes

    async def pool_timeout(*_):
        raise PoolTimeoutError("pool exhausted")

    client, headers, *_ = flow
    create_custom(flow)
    monkeypatch.setattr(chat_routes, "request_state", pool_timeout)
    response = client.post(
        "/api/chat/v1/conversations/chat-requests",
        json={"conversationId": None, "text": "추천해 줘"},
        headers={**headers, "Idempotency-Key": str(uuid4())},
    )
    assert response.status_code == 200
    events = [
        line.removeprefix("event: ") for line in response.text.splitlines() if line.startswith("event: ")
    ]
    assert events == ["accepted", "error"]
    accepted, error = [
        json.loads(line.removeprefix("data: "))
        for line in response.text.splitlines()
        if line.startswith("data: ")
    ]
    assert error["chatRequestId"] == accepted["chatRequestId"]
    assert error["code"] == "COMMON_SERVICE_UNAVAILABLE"
    assert error["quotaCharged"] is True


@pytest.mark.parametrize("enabled", [False, True])
def test_country_preferences_are_validated_saved_and_forwarded(flow, monkeypatch, enabled):
    client, headers, _, _, result, calls = flow
    monkeypatch.setattr(get_settings(), "chat_country_preferences_enabled", enabled)
    era_id = str(uuid4())
    result["catalogOverrides"] = {
        "countries": [{"code": "KR", "label": "한국"}, {"code": "US", "label": "미국"}],
        "eras": [{"id": era_id}],
    }
    base = "/api/chat/v1"
    create_headers = {**headers, "Idempotency-Key": str(uuid4())}
    for invalid in (["kr"], ["KR", "KR"], ["ZZ"], None):
        rejected = client.post(
            f"{base}/personas", headers=create_headers, json={"genreIds": GENRES, "countryCodes": invalid}
        )
        assert rejected.status_code == 400
        assert rejected.json()["error"]["code"] == "COMMON_INVALID_INPUT"

    created = client.post(
        f"{base}/personas",
        headers=create_headers,
        json={"genreIds": GENRES, "countryCodes": ["US", "KR"], "eraIds": [era_id]},
    )
    assert created.status_code == 201
    persona = created.json()["data"]["persona"]
    assert persona["preferences"]["countryCodes"] == ["US", "KR"]
    path = f"{base}/personas/{persona['personaId']}"
    prefs = {"genreIds": GENRES, "ottProviderIds": []}
    for patch in ({"name": "새 이름"}, {"preferences": prefs}):
        updated = client.patch(path, headers=headers, json=patch)
        assert updated.status_code == 200
        assert updated.json()["data"]["persona"]["preferences"]["countryCodes"] == ["US", "KR"]

    saved = client.get(f"{base}/users/me/preferences", headers=headers).json()["data"]["preferences"]
    assert saved == {**prefs, "countryCodes": ["US", "KR"], "eraIds": [era_id]}
    response = client.post(
        f"{base}/conversations/chat-requests",
        headers={**headers, "Idempotency-Key": str(uuid4())},
        json={"conversationId": None, "text": "추천해줘"},
    )
    assert "event: done" in response.text
    forwarded = calls[-1]["preferences"]
    assert forwarded["eraIds"] == [era_id]
    if enabled:
        assert forwarded["countryCodes"] == ["US", "KR"]
    else:
        assert "countryCodes" not in forwarded

    cleared = client.patch(path, headers=headers, json={"preferences": {**prefs, "countryCodes": []}})
    assert cleared.status_code == 200
    assert cleared.json()["data"]["persona"]["preferences"]["countryCodes"] == []
    assert client.get(f"{base}/users/me/preferences", headers=headers).json()["data"]["preferences"] == {
        **prefs,
        "countryCodes": [],
        "eraIds": [era_id],
    }


def test_agent_visit_and_offer_are_idempotent_and_first_message_is_private(flow):
    client, headers, token, url, result, calls = flow
    create_custom(flow)
    result["dwellResponse"] = {
        "action": "RECOMMEND",
        "keyword": {"type": "GENRE", "name": "스릴러"},
        "reasonCode": "JUDGED",
        "metadata": {"promptVersion": "v1", "modelVersion": "v1"},
    }
    base = "/api/chat/v1"
    first, second = str(uuid4()), str(uuid4())
    body = {
        "visitId": str(uuid4()),
        "openedContents": [
            {"contentId": first, "source": "PERSON", "personId": "21"},
            {"contentId": second, "source": "SEARCH", "personId": None},
            {"contentId": first, "source": "PERSON", "personId": "22"},
            {"contentId": first, "source": "SEARCH", "personId": None},
        ],
        "clickedPeople": [{"personId": str(n), "count": 1 if n != 1 else 2} for n in range(1, 23)],
        "searchCount": 0,
    }
    judgment = client.post(f"{base}/agent/judgments", headers=headers, json=body)
    assert judgment.status_code == 200
    offer = judgment.json()["data"]
    assert offer["action"] == "RECOMMEND"
    assert client.post(f"{base}/agent/judgments", headers=headers, json=body).json()["data"] == offer
    assert len(result["dwellCalls"]) == 1
    sent = result["dwellCalls"][0]
    assert "visitId" not in sent
    assert sent["openedContents"] == [
        {"contentId": second, "source": "SEARCH", "personId": None},
        {"contentId": first, "source": "PERSON", "personId": "22"},
    ]
    assert {item["personId"] for item in sent["clickedPeople"]} == {"1", *(str(n) for n in range(4, 23))}

    path = f"{base}/agent/offers/{offer['offerId']}/chat-requests"
    other = {"Authorization": "Bearer " + token(actor_id=str(uuid4()), sub=str(uuid4()))}
    assert client.post(path, headers=other).status_code == 404
    accepted = client.post(path, headers=headers)
    assert accepted.status_code == 202, accepted.text
    ref = accepted.json()["data"]["chatRequest"]
    with psycopg.connect(url) as conn:
        conn.execute(
            "UPDATE chat.agent_visits SET expires_at=clock_timestamp()-interval '1 second' WHERE offer_id=%s",
            (offer["offerId"],),
        )
    replay = client.post(path, headers=headers)
    assert replay.status_code == 200
    assert replay.json()["data"]["chatRequest"]["chatRequestId"] == ref["chatRequestId"]
    for _ in range(100):
        status = client.get(f"{base}/chat-requests/{ref['chatRequestId']}", headers=headers).json()["data"][
            "chatRequest"
        ]
        if status["status"] != "PROCESSING":
            break
        threading.Event().wait(0.02)
    assert status["status"] == "COMPLETED", status
    assert status["userMessageId"] is None
    assert status["assistantMessage"]["recommendation"]["items"][0]["content"]["contentId"] == CONTENT
    assert "스릴러" in calls[-1]["query"]
    detail = client.get(f"{base}/conversations/{ref['conversationId']}", headers=headers)
    with psycopg.connect(url) as conn:
        date = conn.execute(
            "SELECT created_at AT TIME ZONE 'Asia/Seoul' FROM chat.conversations WHERE conversation_id=%s",
            (ref["conversationId"],),
        ).fetchone()[0]
    assert detail.json()["data"]["conversation"]["title"] == f"스릴러 작품 추천 ({date.month}/{date.day})"
    history = client.get(f"{base}/conversations/{ref['conversationId']}/messages", headers=headers).json()[
        "data"
    ]
    assert [item["role"] for item in history["items"]] == ["ASSISTANT"]
    quota = client.get(f"{base}/message-quota", headers=headers).json()["data"]
    assert quota["chatQuota"]["used"] == 1


@pytest.mark.parametrize("enabled,legacy", [(True, False), (False, False), (True, True)])
def test_agent_person_stays_private_and_restores_original_name(flow, monkeypatch, enabled, legacy):
    client, headers, _, url, result, calls = flow
    monkeypatch.setenv("CHAT_AGENT_PERSON_ENABLED", str(enabled))
    get_settings.cache_clear()
    create_custom(flow)
    name = "Michael Pare\u0301"
    person = {"personId": "123", "name": name}
    result["dwellResponse"] = {
        "action": "RECOMMEND",
        "keyword": {"type": "PERSON", **person},
        "reasonCode": "JUDGED",
        "metadata": {"promptVersion": "v1", "modelVersion": "v1"},
    }
    response = rag_response([{"contentId": CONTENT, "reason": "취향에 맞아요"}])
    interpretation = response["interpretation"]
    if enabled and not legacy:
        interpretation["filters"] = {"people": [name], "personRefs": [person]}
        interpretation["conditionSources"] = {
            "filters.people": "CURRENT_TEXT",
            "filters.personRefs": "CURRENT_TEXT",
        }
        result["contractResponse"] = response

    base = "/api/chat/v1"
    path = f"{base}/agent/judgments"
    visit = {"visitId": str(uuid4()), "openedContents": [], "clickedPeople": [], "searchCount": 0}
    offer = client.post(path, headers=headers, json=visit).json()["data"]
    assert offer["keyword"] == {"type": "PERSON", "name": name}
    if legacy:
        with psycopg.connect(url) as conn:
            conn.execute(
                "UPDATE chat.agent_visits SET keyword=keyword-'personId' WHERE offer_id=%s",
                (offer["offerId"],),
            )
    assert client.post(path, headers=headers, json=visit).json()["data"] == offer

    accepted = client.post(f"{base}/agent/offers/{offer['offerId']}/chat-requests", headers=headers)
    assert accepted.status_code == 202, accepted.text
    ref = accepted.json()["data"]["chatRequest"]
    for _ in range(100):
        status = client.get(f"{base}/chat-requests/{ref['chatRequestId']}", headers=headers).json()["data"][
            "chatRequest"
        ]
        if status["status"] != "PROCESSING":
            break
        threading.Event().wait(0.02)
    assert status["status"] == "COMPLETED", status
    assert "personId" not in json.dumps(status)
    assert calls[0]["query"] == "Michael Paré의 출연작이나 연출작 추천해 줘"
    if not enabled or legacy:
        assert "person" not in calls[0]
        return
    assert calls[0]["person"] == person
    monkeypatch.setenv("CHAT_AGENT_PERSON_ENABLED", "false")
    get_settings.cache_clear()

    followup = client.post(
        f"{base}/conversations/chat-requests",
        headers={**headers, "Idempotency-Key": str(uuid4())},
        json={"conversationId": ref["conversationId"], "text": "다른 거 보여줘"},
    )
    assert followup.status_code == 200 and "event: done" in followup.text, followup.text
    assert "person" not in calls[1]
    assert calls[1]["previousInterpretation"] == interpretation


@pytest.mark.parametrize(
    "name,person_id", [(" 배우", "123"), ("배우 ", "123"), ("가" * 101, "123"), ("배우", "1" * 19)]
)
def test_agent_rejects_unusable_person_without_issuing_offer(flow, name, person_id):
    client, headers, _, _, result, _ = flow
    create_custom(flow)
    result["dwellResponse"] = {
        "action": "RECOMMEND",
        "keyword": {"type": "PERSON", "name": name, "personId": person_id},
        "reasonCode": "JUDGED",
        "metadata": {"promptVersion": "v1", "modelVersion": "v1"},
    }
    path = "/api/chat/v1/agent/judgments"
    visit = {"visitId": str(uuid4()), "openedContents": [], "clickedPeople": [], "searchCount": 0}
    for _ in range(2):
        response = client.post(path, headers=headers, json=visit)
        assert response.status_code == 200, response.text
        assert response.json()["data"] == {"action": "NONE"}
    assert len(result["dwellCalls"]) == 1


def test_agent_judgment_counts_distinct_visits_and_replays_none(flow):
    client, headers, _, _, result, _ = flow
    create_custom(flow)
    result["dwellResponse"] = {
        "action": "NONE",
        "reasonCode": "JUDGED",
        "metadata": {"promptVersion": "v1", "modelVersion": "v1"},
    }
    path = "/api/chat/v1/agent/judgments"
    for _ in range(6):
        body = {"visitId": str(uuid4()), "openedContents": [], "clickedPeople": [], "searchCount": 0}
        for _ in range(2):
            response = client.post(path, headers=headers, json=body)
            assert response.status_code == 200, response.text
            assert response.json()["data"] == {"action": "NONE"}
    assert len(result["dwellCalls"]) == 5
    quota = client.get("/api/chat/v1/message-quota", headers=headers).json()["data"]
    assert quota["chatQuota"]["used"] == 0


def test_concurrent_agent_judgment_does_not_call_agent_twice(flow, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    from app.services import dwell

    client, headers, *_ = flow
    create_custom(flow)
    started, release = threading.Event(), threading.Event()
    calls = 0

    async def delayed_judgment(*_):
        nonlocal calls
        calls += 1
        started.set()
        assert await asyncio.to_thread(release.wait, 4)
        return None

    monkeypatch.setattr(dwell, "request_dwell_judgment", delayed_judgment)
    path = "/api/chat/v1/agent/judgments"
    body = {"visitId": str(uuid4()), "openedContents": [], "clickedPeople": [], "searchCount": 0}
    with ThreadPoolExecutor(max_workers=1) as executor:
        original = executor.submit(client.post, path, headers=headers, json=body)
        try:
            assert started.wait(4)
            duplicate = client.post(path, headers=headers, json=body)
            assert duplicate.status_code == 202
            assert duplicate.json()["data"] == {"status": "PROCESSING"}
        finally:
            release.set()
        assert original.result().json()["data"] == {"action": "NONE"}
    assert client.post(path, headers=headers, json=body).json()["data"] == {"action": "NONE"}
    assert calls == 1


def test_agent_judgment_without_custom_persona_does_not_call_or_count(flow):
    client, headers, _, url, result, _ = flow
    result["dwellResponse"] = {
        "action": "RECOMMEND",
        "keyword": {"type": "GENRE", "name": "스릴러"},
        "reasonCode": "JUDGED",
        "metadata": {"promptVersion": "v1", "modelVersion": "v1"},
    }
    base = "/api/chat/v1"
    path = f"{base}/agent/judgments"
    visit_id = str(uuid4())
    body = {"visitId": visit_id, "openedContents": [], "clickedPeople": [], "searchCount": 0}

    response = client.post(path, headers=headers, json=body)
    assert response.status_code == 200
    assert response.json()["data"] == {"action": "NONE"}
    assert result.get("dwellCalls", []) == []
    with psycopg.connect(url) as conn:
        assert conn.execute(
            "SELECT reserved_on FROM chat.agent_visits WHERE visit_id=%s", (visit_id,)
        ).fetchone() == (None,)
    assert client.get(f"{base}/message-quota", headers=headers).json()["data"]["chatQuota"]["used"] == 0

    create_custom(flow)
    assert client.post(path, headers=headers, json=body).json()["data"] == {"action": "NONE"}
    assert result.get("dwellCalls", []) == []
    new_visit = client.post(path, headers=headers, json={**body, "visitId": str(uuid4())})
    assert new_visit.status_code == 200
    assert new_visit.json()["data"]["action"] == "RECOMMEND"
    assert len(result["dwellCalls"]) == 1


def test_plot_search_restores_notice_and_keeps_conversation_exclusion(flow, notice_flag):
    _, _, _, _, result, calls = flow
    persona = create_custom(flow)
    notice = condition_notice("TV_RUNTIME_UNSUPPORTED", filters={"media": "tv", "runtimeMax": 30})
    notice["interpretation"].update(intent="title_search", semanticQuery="무전기로 사건을 푸는 형사")
    result["contractResponse"] = notice
    _, state = send_chat(flow, persona, "30분 이내 TV 작품이었어")
    assert "시간 조건을 빼고" in state["assistantMessage"]["text"]

    found = rag_response([{"contentId": CONTENT, "reason": "형사가 무전기로 사건을 풀어요."}])
    found["interpretation"].update(intent="title_search", semanticQuery="무전기로 사건을 푸는 형사")
    result["contractResponse"] = found
    _, state = send_chat(flow, persona, "시간 조건은 빼줘")
    assert calls[-1]["previousInterpretation"] == notice["interpretation"]
    assert calls[-1]["previousConditionNoticeCode"] == "TV_RUNTIME_UNSUPPORTED"
    assert state["assistantMessage"]["text"].startswith("말씀하신 줄거리와 비슷한 작품을 찾았어요.")
    assert state["assistantMessage"]["recommendation"]["items"][0]["content"]["contentId"] == CONTENT

    empty = rag_response()
    empty["interpretation"] = found["interpretation"]
    result["contractResponse"] = empty
    _, state = send_chat(flow, persona, "다른 3개 보기")
    assert calls[-1]["previousInterpretation"] == found["interpretation"]
    assert calls[-1]["excludedContentIds"] == [CONTENT]
    assert state["assistantMessage"]["text"].startswith("조건에 맞는 작품을 찾지 못했어요.")


def test_plot_search_change_notices_restore_last_applied_state(flow, notice_flag):
    _, _, _, _, result, calls = flow
    persona = create_custom(flow)
    applied = rag_response()
    applied["interpretation"].update(intent="title_search", semanticQuery="무전기로 사건을 푸는 형사")
    result["contractResponse"] = applied
    send_chat(flow, persona, "무전기로 사건을 푸는 작품 뭐였지")

    for code in ("CONDITION_LIMIT_EXCEEDED", "CONDITION_TARGET_UNSPECIFIED"):
        notice = condition_notice(code)
        notice["interpretation"] = applied["interpretation"]
        result["contractResponse"] = notice
        response, _ = send_chat(flow, persona, "그 조건은 빼줘")
        assert "event: done" in response.text

    result["contractResponse"] = rag_response()
    response, _ = send_chat(flow, persona, "예능 추천해줘")
    assert "event: done" in response.text
    assert calls[-1]["previousInterpretation"] == applied["interpretation"]
    assert calls[-1]["previousChangeNotApplied"] is True
    assert "previousConditionNoticeCode" not in calls[-1]


@pytest.mark.parametrize(
    ("media", "genre", "keep_runtime"),
    [
        ("movie", None, True),
        ("tv", None, False),
        ("movie", "로맨스", True),
        ("movie", "어린이", False),
        ("movie", "뉴스", False),
        ("movie", "리얼리티", False),
        ("movie", "토크쇼", False),
    ],
)
def test_agent_alternative_is_persisted_and_starts_fresh_in_same_conversation(
    flow, monkeypatch, media, genre, keep_runtime
):
    client, headers, _, url, result, calls = flow
    monkeypatch.setenv("CHAT_AGENT_PERSON_ENABLED", "true")
    monkeypatch.setenv("RECOMMEND_WATCHED_CONTENT_IDS_ENABLED", "true")
    get_settings.cache_clear()
    create_custom(flow)
    result["dwellResponse"] = {
        "action": "RECOMMEND",
        "keyword": {"type": "GENRE", "name": "스릴러"},
        "alternatives": [
            {"type": "GENRE", "name": genre or "로맨스"},
            {"type": "PERSON", "name": "김가람", "personId": "12", "role": "DIRECTOR"},
        ],
        "reasonCode": "JUDGED",
        "metadata": {"promptVersion": "v1", "modelVersion": "v1"},
    }
    base = "/api/chat/v1"
    offer = client.post(
        f"{base}/agent/judgments",
        headers=headers,
        json={"visitId": str(uuid4()), "openedContents": [], "clickedPeople": [], "searchCount": 0},
    ).json()["data"]
    assert "alternatives" not in offer
    ref = client.post(f"{base}/agent/offers/{offer['offerId']}/chat-requests", headers=headers).json()[
        "data"
    ]["chatRequest"]
    conversation = ref["conversationId"]
    for _ in range(100):
        state = client.get(f"{base}/chat-requests/{ref['chatRequestId']}", headers=headers).json()["data"][
            "chatRequest"
        ]
        if state["status"] != "PROCESSING":
            break
        threading.Event().wait(0.02)
    assert state["status"] == "COMPLETED"
    watched = str(uuid4())
    with psycopg.connect(url) as conn:
        conn.execute(
            """
            UPDATE chat.messages
            SET payload=jsonb_set(
                jsonb_set(payload, '{executionVersions,interpretation,effectiveConditions}',
                    '{"minRuntimeMinutes":60,"excludeWatched":true}'::jsonb),
                '{executionVersions,interpretation,filters,media}', to_jsonb(%s::text))
            WHERE message_id=(SELECT assistant_message_id FROM chat.chat_requests WHERE chat_request_id=%s)
            """,
            (media, ref["chatRequestId"]),
        )
        conn.execute(
            "INSERT INTO chat.watch_click_summaries(actor_id,content_id,last_ott_provider_id) "
            "SELECT actor_id,%s,%s FROM chat.chat_requests WHERE chat_request_id=%s",
            (watched, OTT, ref["chatRequestId"]),
        )
    detail = client.get(f"{base}/conversations/{conversation}", headers=headers).json()["data"]
    assert detail["agentAlternatives"] == [
        {"index": 0, "type": "GENRE", "name": genre or "로맨스"},
        {"index": 1, "type": "PERSON", "name": "김가람", "role": "DIRECTOR"},
    ]
    message = {
        "conversationId": conversation,
        "text": "다른 관심사",
        "agentAlternativeIndex": 0 if genre else 1,
    }
    keyed = {**headers, "Idempotency-Key": str(uuid4())}
    path = f"{base}/conversations/chat-requests"
    null_response = client.post(path, headers=keyed, json={**message, "agentAlternativeIndex": None})
    assert null_response.status_code == 400
    assert null_response.json()["error"]["code"] == "COMMON_INVALID_INPUT"
    assert client.get(f"{base}/message-quota", headers=headers).json()["data"]["chatQuota"]["used"] == 1
    assert len(calls) == 1

    invalid_response = client.post(path, headers=keyed, json={**message, "agentAlternativeIndex": 2})
    assert invalid_response.status_code == 400
    assert client.get(f"{base}/message-quota", headers=headers).json()["data"]["chatQuota"]["used"] == 1

    result["recommendations"] = []
    response = client.post(path, headers=keyed, json=message)
    assert response.status_code == 200, response.text
    assert "event: result" in response.text
    if genre:
        assert calls[-1]["query"] == f"영화와 TV 작품을 가리지 않고 {genre} 장르 작품 추천해 줘"
        assert "person" not in calls[-1]
    else:
        assert calls[-1]["query"] == "김가람 감독의 영화 연출작을 추천해 줘"
        assert calls[-1]["person"] == {"personId": "12", "name": "김가람", "role": "DIRECTOR"}
    assert calls[-1]["previousInterpretation"] is None
    expected_overrides = {"excludeWatched": True}
    if keep_runtime:
        expected_overrides["minRuntimeMinutes"] = 60
    assert calls[-1]["finalOverrides"] == expected_overrides
    assert calls[-1]["watchedContentIds"] == [watched]
    assert calls[-1]["excludedContentIds"] == [CONTENT]
    assert "previousConditionNoticeCode" not in calls[-1]
    assert "previousChangeNotApplied" not in calls[-1]
    assert client.post(path, headers=keyed, json=message).status_code == 200
    assert len(calls) == 2
    assert client.get(f"{base}/message-quota", headers=headers).json()["data"]["chatQuota"]["used"] == 2
    get_settings.cache_clear()
