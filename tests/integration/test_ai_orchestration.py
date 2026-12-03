import json
from datetime import datetime
from uuid import uuid4

import httpx
import psycopg
import pytest

from app.main import app
from tests.integration.test_chat_flow import create_custom
from tests.integration.test_chat_flow import flow as flow_fixture
from tests.rag_fixtures import rag_response

flow = flow_fixture


def test_persona_creation_never_calls_recommend(flow):
    client, headers, *_ = flow
    original = app.state.provider_transport
    old_calls = []

    def provider(request):
        if request.url.path == "/internal/v1/persona-profiles":
            old_calls.append(request)
            return httpx.Response(500)
        return original.handle_request(request)

    app.state.provider_transport = httpx.MockTransport(provider)
    try:
        create_custom(flow)
        assert not old_calls
        assert any(
            "persona-v1" in p["systemInstruction"]["parts"][0]["text"] for p in app.state.test_ai_calls
        )
    finally:
        app.state.provider_transport = original


def test_old_recommend_response_is_rejected(flow):
    client, headers, *_ = flow
    create_custom(flow)
    original = app.state.provider_transport

    def old(request):
        if request.url.path == "/internal/v1/recommendations":
            return httpx.Response(
                200, json={"responseType": "RECOMMEND", "replyText": "old", "recommendations": []}
            )
        return original.handle_request(request)

    app.state.provider_transport = httpx.MockTransport(old)
    try:
        r = client.post(
            "/api/chat/v1/conversations/chat-requests",
            json={"conversationId": None, "text": "추천"},
            headers={**headers, "Idempotency-Key": str(uuid4())},
        )
        assert "event: error" in r.text and "event: done" not in r.text
        assert "AI_UPSTREAM_ERROR" in r.text
    finally:
        app.state.provider_transport = original


def test_chat_processing_deadline_is_fifteen_seconds(api):
    import asyncio

    import psycopg

    from app.adapters.auth import actor_from_token
    from app.schemas.chat import ConversationChatInput
    from app.services.chat import accept_chat

    client, headers, _, url = api
    create_custom(api)
    actor = asyncio.run(actor_from_token(headers["Authorization"]))
    accepted, _ = asyncio.run(
        accept_chat(actor, ConversationChatInput(conversationId=None, text="pending"), str(uuid4()))
    )
    with psycopg.connect(url) as conn:
        seconds = conn.execute(
            "SELECT EXTRACT(EPOCH FROM processing_deadline_at-created_at) FROM chat.chat_requests WHERE chat_request_id=%s",
            (accepted["chatRequestId"],),
        ).fetchone()[0]
    assert seconds == 15


def test_blank_content_title_is_not_sent_as_a_recommendation(flow):
    from tests.integration.test_persona_api import GENRES, SYSTEM

    client, headers, *_ = flow
    original = app.state.provider_transport

    def provider(request):
        response = original.handle_request(request)
        if request.url.path == "/internal/v1/contents":
            data = response.json()
            data["items"][0]["content"]["title"] = "   "
            return httpx.Response(200, json=data)
        return response

    app.state.provider_transport = httpx.MockTransport(provider)
    try:
        response = client.post(
            "/api/chat/v1/recommendations",
            json={"personaId": SYSTEM, "genreIds": GENRES},
            headers={**headers, "Idempotency-Key": str(uuid4())},
        )
        assert response.status_code == 502, "AI-EMPTY-TITLE"
    finally:
        app.state.provider_transport = original


def test_recommend_input_error_reaches_sync_and_sse_clients(flow):
    from tests.integration.test_persona_api import GENRES, SYSTEM

    client, headers, *_ = flow
    create_custom(flow)
    original = app.state.provider_transport
    calls = []

    def provider(request):
        if request.url.path == "/internal/v1/recommendations":
            calls.append(request)
            return httpx.Response(
                400, json={"error": {"code": "UNKNOWN_OR_INACTIVE_OPTION", "message": "private-debug"}}
            )
        return original.handle_request(request)

    app.state.provider_transport = httpx.MockTransport(provider)
    try:
        response = client.post(
            "/api/chat/v1/recommendations",
            json={"personaId": SYSTEM, "genreIds": GENRES},
            headers={**headers, "Idempotency-Key": str(uuid4())},
        )
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "UNKNOWN_OR_INACTIVE_OPTION"
        response = client.post(
            "/api/chat/v1/conversations/chat-requests",
            json={"conversationId": None, "text": "추천"},
            headers={**headers, "Idempotency-Key": str(uuid4())},
        )
        assert response.status_code == 200
        assert "event: error" in response.text
        assert "UNKNOWN_OR_INACTIVE_OPTION" in response.text
        assert "private-debug" not in response.text
        assert "event: done" not in response.text
        chunks = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
        identity = chunks[0]["chatRequestId"]
        state = client.get(f"/api/chat/v1/chat-requests/{identity}", headers=headers).json()["data"][
            "chatRequest"
        ]
        assert state["status"] == "FAILED"
        assert state["error"]["code"] == "UNKNOWN_OR_INACTIVE_OPTION"
        assert "private-debug" not in state["error"]["message"]
        assert len(calls) == 2
    finally:
        app.state.provider_transport = original


def test_zero_candidates_complete_with_empty_recommendation(flow):
    client, headers, _, _, result, searches = flow
    create_custom(flow)
    result["recommendations"] = []
    result["replyText"] = "결과가 없습니다. 조건을 바꿔 주세요."
    response = client.post(
        "/api/chat/v1/conversations/chat-requests",
        json={"conversationId": None, "text": "추천"},
        headers={**headers, "Idempotency-Key": str(uuid4())},
    )
    assert "event: done" in response.text
    assert "event: error" not in response.text
    assert len(searches) == 1
    chunks = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    state = client.get(f"/api/chat/v1/chat-requests/{chunks[0]['chatRequestId']}", headers=headers).json()[
        "data"
    ]["chatRequest"]
    assert state["status"] == "COMPLETED"


def send(flow, persona, text="추천", **body):
    client, headers, *_ = flow
    existing = client.get("/api/chat/v1/conversations", headers=headers).json()["data"]["items"]
    conversation = next((item["conversationId"] for item in existing if item["personaId"] == persona), None)
    r = client.post(
        "/api/chat/v1/conversations/chat-requests",
        json={"conversationId": conversation, "text": text, **body},
        headers={**headers, "Idempotency-Key": str(uuid4())},
    )
    frames = [json.loads(x[6:]) for x in r.text.splitlines() if x.startswith("data: ")]
    return r, frames[0]["chatRequestId"]


def test_fixed_general_message_keeps_history_without_chat_ai(flow):
    client, headers, _, url, result, calls = flow
    persona = create_custom(flow)
    app.state.test_ai_calls.clear()
    result["recommendations"] = None
    r, identity = send(flow, persona, "안녕")
    assert "event: done" in r.text and "event: result" not in r.text, "RAG-FIXED-OUT-OF-SCOPE"
    assert not app.state.test_ai_calls and len(calls) == 1, "RAG-NO-CHAT-AI"
    state = client.get(f"/api/chat/v1/chat-requests/{identity}", headers=headers).json()["data"][
        "chatRequest"
    ]
    assert "콘텐츠 추천" in state["assistantMessage"]["text"], "RAG-GENERAL-FIXED-TEXT"
    assert state["assistantMessage"]["recommendation"] is None
    assert set(calls[0]) == {
        "contractVersion",
        "requestId",
        "deadlineAt",
        "requestKind",
        "query",
        "preferences",
        "conditions",
        "finalOverrides",
        "previousInterpretation",
        "excludedContentIds",
        "targetCount",
    }, "RAG-NO-PRIVATE-CONTEXT"


def test_recommend_budget_is_subtracted_from_worker_deadline(flow):
    _, _, _, url, _, calls = flow
    persona = create_custom(flow)
    _, identity = send(flow, persona)
    with psycopg.connect(url) as conn:
        deadline = conn.execute(
            "SELECT processing_deadline_at FROM chat.chat_requests WHERE chat_request_id=%s", (identity,)
        ).fetchone()[0]
    sent = datetime.fromisoformat(calls[0]["deadlineAt"])
    assert (deadline - sent).total_seconds() == 2, "RAG-RESERVED-COMPLETION-BUDGET"


def test_fallback_preserves_provenance_through_history(flow):
    client, headers, _, url, result, calls = flow
    persona = create_custom(flow)
    result["aiGenerated"] = False
    r, identity = send(flow, persona)
    assert "event: done" in r.text
    state = client.get(f"/api/chat/v1/chat-requests/{identity}", headers=headers).json()["data"][
        "chatRequest"
    ]
    assert state["assistantMessage"]["text"].startswith("요청 조건에 가까운 작품이에요."), (
        "RAG-M5-STORED-HEADLINE"
    )
    rec = state["assistantMessage"]["recommendation"]
    assert rec["aiGenerated"] is False, "RAG-FALLBACK-PROVENANCE"
    messages = client.get(
        f"/api/chat/v1/conversations/{state['conversationId']}/messages", headers=headers
    ).json()["data"]["items"]
    assert next(x for x in messages if x["role"] == "ASSISTANT")["recommendation"]["aiGenerated"] is False
    with psycopg.connect(url) as conn:
        payload = conn.execute("SELECT payload FROM chat.messages WHERE role='ASSISTANT'").fetchone()[0]
    assert payload["executionVersions"]["recommend"]["resultCount"] == 1
    assert rec["items"][0]["reason"] == "취향에 맞아요"


def test_previous_state_and_final_overrides_are_transmitted_without_history(flow):
    client, headers, _, url, result, calls = flow
    persona = create_custom(flow)
    result["effectiveConditions"] = {"maxRuntimeMinutes": 30}
    send(flow, persona, "30분 추천")
    result["effectiveConditions"] = {}
    send(
        flow,
        persona,
        "조금 긴 걸로",
        conditions={"maxRuntimeMinutes": 90},
        finalOverrides={"maxRuntimeMinutes": 60},
    )
    assert calls[1]["previousInterpretation"] is not None, "RAG-PREVIOUS-STATE"
    assert calls[1]["previousInterpretation"]["effectiveConditions"] == {"maxRuntimeMinutes": 30}, (
        "RAG-PREVIOUS-STATE"
    )
    assert calls[1]["conditions"] == {"maxRuntimeMinutes": 90}
    assert calls[1]["finalOverrides"] == {"maxRuntimeMinutes": 60}
    assert "conversationMessages" not in calls[1]
    with psycopg.connect(url) as conn:
        first = conn.execute(
            "SELECT input_snapshot FROM chat.chat_requests ORDER BY created_at LIMIT 1"
        ).fetchone()[0]
    assert first["screenConditions"] == {}, "RAG-IMMUTABLE-INPUT"


def test_out_of_scope_does_not_erase_last_interpretation(flow):
    _, _, _, _, result, calls = flow
    persona = create_custom(flow)
    result["effectiveConditions"] = {"minRuntimeMinutes": 60}
    send(flow, persona)
    result["recommendations"] = None
    result["effectiveConditions"] = {}
    send(flow, persona, "안녕")
    send(flow, persona, "다시 추천")
    assert calls[2]["previousInterpretation"]["effectiveConditions"] == {"minRuntimeMinutes": 60}, (
        "RAG-STATE-NOT-ERASED"
    )


def test_clarification_is_stored_for_follow_up(flow):
    _, _, _, _, _, calls = flow
    persona = create_custom(flow)
    original = app.state.provider_transport
    count = 0

    def provider(request):
        nonlocal count
        if request.url.path == "/internal/v1/recommendations":
            count += 1
            if count == 1:
                calls.append(json.loads(request.content))
                return httpx.Response(
                    200, json=rag_response(kind="CLARIFY", effective={"excludeWatched": False})
                )
        return original.handle_request(request)

    app.state.provider_transport = httpx.MockTransport(provider)
    try:
        r, _ = send(flow, persona, "추천")
        assert "어떤 작품" in r.text
        send(flow, persona, "코미디")
        assert calls[1]["previousInterpretation"] is not None, "RAG-CLARIFY-STATE"
        assert calls[1]["previousInterpretation"]["intent"] == "clarify", "RAG-CLARIFY-STATE"
    finally:
        app.state.provider_transport = original


@pytest.mark.parametrize(
    "status,code", [(504, "AI_TIMEOUT"), (503, "AI_UNAVAILABLE"), (502, "AI_UPSTREAM_ERROR")]
)
def test_upstream_failure_is_not_a_normal_empty_result(flow, status, code):
    client, headers, _, _, _, calls = flow
    persona = create_custom(flow)
    original = app.state.provider_transport

    def provider(request):
        if request.url.path == "/internal/v1/recommendations":
            calls.append(json.loads(request.content))
            return httpx.Response(status, json={"error": {"code": code}})
        return original.handle_request(request)

    app.state.provider_transport = httpx.MockTransport(provider)
    try:
        r, _ = send(flow, persona)
        assert "event: error" in r.text and code in r.text, "RAG-UPSTREAM-ERROR-MAPPING"
        assert "event: done" not in r.text and len(calls) == 1
    finally:
        app.state.provider_transport = original


def test_confirmed_watched_uses_only_own_actor_before_search(flow):
    import jwt

    from tests.integration.test_chat_flow import CONTENT, OTT

    client, headers, token, url, result, calls = flow
    persona = create_custom(flow)
    own_actor = jwt.decode(headers["Authorization"].split()[1], options={"verify_signature": False})[
        "actor_id"
    ]
    other_actor, other_content = str(uuid4()), str(uuid4())
    other_headers = {"Authorization": "Bearer " + token(actor_id=other_actor, sub=str(uuid4()))}
    assert client.get("/api/chat/v1/personas", headers=other_headers).status_code == 200
    with psycopg.connect(url) as conn:
        for actor, content in ((own_actor, CONTENT), (other_actor, other_content)):
            conn.execute(
                "INSERT INTO chat.watch_click_summaries(actor_id,content_id,last_ott_provider_id) VALUES (%s,%s,%s)",
                (actor, content, OTT),
            )
    result["effectiveConditions"] = {"excludeWatched": True}
    r, identity = send(flow, persona, finalOverrides={"excludeWatched": True})
    assert "event: done" in r.text
    assert calls[0]["excludedContentIds"] == [CONTENT], "RAG-WATCHED-ACTOR-ISOLATION"
    state = client.get(f"/api/chat/v1/chat-requests/{identity}", headers=headers).json()["data"][
        "chatRequest"
    ]
    assert state["assistantMessage"]["recommendation"]["items"] == []
