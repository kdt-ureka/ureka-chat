import json
from uuid import uuid4

import httpx
import pytest

from app.main import app
from tests.integration.test_chat_flow import create_custom
from tests.integration.test_chat_flow import flow as flow_fixture

flow = flow_fixture


def test_ordinary_chat_uses_chat_ai_without_search(flow):
    client, headers, *_ = flow
    persona = create_custom(flow)
    stages = []

    def ai(request):
        payload = json.loads(request.content)
        stage = payload["systemInstruction"]["parts"][0]["text"].splitlines()[0]
        stages.append(stage)
        value = (
            {"intent": "CHAT", "query": "", "conditions": {}}
            if stage == "interpret-v1"
            else {"replyText": "안녕하세요", "recommendations": None}
        )
        return httpx.Response(
            200, json={"candidates": [{"content": {"parts": [{"text": json.dumps(value)}]}}]}
        )

    app.state.ai_transport = httpx.MockTransport(ai)
    original = app.state.provider_transport
    searches = []

    def provider(request):
        if request.url.path == "/internal/v1/recommendations":
            searches.append(request)
        return original.handle_request(request)

    app.state.provider_transport = httpx.MockTransport(provider)
    response = client.post(
        f"/api/chat/v1/personas/{persona}/chat-requests",
        json={"text": "안녕"},
        headers={**headers, "Idempotency-Key": str(uuid4())},
    )
    app.state.provider_transport = original
    del app.state.ai_transport
    assert stages == ["interpret-v1", "answer-v1"], "AI-CHAT-OWNERSHIP"
    assert not searches
    assert "event: done" in response.text and "event: result" not in response.text


def test_rag_search_contract_omits_private_context(flow):
    client, headers, _, _, _, calls = flow
    persona = create_custom(flow)
    response = client.post(
        f"/api/chat/v1/personas/{persona}/chat-requests",
        json={"text": "추천해줘"},
        headers={**headers, "Idempotency-Key": str(uuid4())},
    )
    assert "event: done" in response.text
    assert calls[-1]["contractVersion"] == "recommend-search-v2"
    assert set(calls[-1]) == {
        "contractVersion",
        "requestId",
        "deadlineAt",
        "query",
        "preferences",
        "conditions",
        "excludedContentIds",
        "targetCount",
    }


def test_answer_cannot_invent_recommendation(flow):
    client, headers, *_ = flow
    persona = create_custom(flow)
    original = app.state.ai_transport

    def ai(request):
        if "answer-v1" in json.loads(request.content)["systemInstruction"]["parts"][0]["text"]:
            value = {
                "replyText": "invented",
                "recommendations": [{"contentId": str(uuid4()), "reason": "made up"}],
            }
            return httpx.Response(
                200, json={"candidates": [{"content": {"parts": [{"text": json.dumps(value)}]}}]}
            )
        return original.handle_request(request)

    app.state.ai_transport = httpx.MockTransport(ai)
    try:
        r = client.post(
            f"/api/chat/v1/personas/{persona}/chat-requests",
            json={"text": "추천"},
            headers={**headers, "Idempotency-Key": str(uuid4())},
        )
        assert "event: error" in r.text and "event: done" not in r.text
        assert "AI_UPSTREAM_ERROR" in r.text
    finally:
        app.state.ai_transport = original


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
    persona = create_custom(flow)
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
            f"/api/chat/v1/personas/{persona}/chat-requests",
            json={"text": "추천"},
            headers={**headers, "Idempotency-Key": str(uuid4())},
        )
        assert "event: error" in r.text and "event: done" not in r.text
        assert "AI_UPSTREAM_ERROR" in r.text
    finally:
        app.state.provider_transport = original


def test_interpreted_conditions_persist_without_overriding_explicit_input(flow):
    client, headers, _, _, _, calls = flow
    persona = create_custom(flow)
    original = app.state.ai_transport
    interpretations = 0

    def ai(request):
        nonlocal interpretations
        if json.loads(request.content)["systemInstruction"]["parts"][0]["text"].startswith("interpret-v1"):
            interpretations += 1
            conditions = {"maxRuntimeMinutes": 30} if interpretations == 1 else {}
            value = {"intent": "RAG", "query": "search", "conditions": conditions}
            return httpx.Response(
                200, json={"candidates": [{"content": {"parts": [{"text": json.dumps(value)}]}}]}
            )
        return original.handle_request(request)

    app.state.ai_transport = httpx.MockTransport(ai)
    try:
        path = f"/api/chat/v1/personas/{persona}/chat-requests"
        for body in [
            {"text": "30분짜리 추천"},
            {"text": "다시"},
            {"text": "직접 지정", "finalOverrides": {"maxRuntimeMinutes": 20}},
        ]:
            r = client.post(path, json=body, headers={**headers, "Idempotency-Key": str(uuid4())})
            assert "event: done" in r.text
        assert [x["conditions"]["maxRuntimeMinutes"] for x in calls] == [30, 30, 20]
    finally:
        app.state.ai_transport = original


def test_chat_processing_deadline_is_fifteen_seconds(api):
    import asyncio

    import psycopg

    from app.adapters.auth import actor_from_token
    from app.schemas.chat import ChatInput
    from app.services.chat import accept_chat

    client, headers, _, url = api
    persona = create_custom(api)
    actor = asyncio.run(actor_from_token(headers["Authorization"]))
    accepted, _ = asyncio.run(accept_chat(actor, persona, ChatInput(text="pending"), str(uuid4())))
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
    persona = create_custom(flow)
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
            f"/api/chat/v1/personas/{persona}/chat-requests",
            json={"text": "추천"},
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


def test_partial_answer_retries_only_answer_and_saves_all_three(flow):
    import psycopg

    client, headers, _, url, result, searches = flow
    persona = create_custom(flow)
    ids = [str(uuid4()) for _ in range(3)]
    result["recommendations"] = [{"contentId": x, "reason": "evidence"} for x in ids]
    original_provider, original_ai = app.state.provider_transport, app.state.ai_transport
    counts = {"interpret": 0, "answer": 0}

    def provider(request):
        if request.url.path == "/internal/v1/contents":
            template = original_provider.handle_request(request).json()["items"][0]
            return httpx.Response(
                200,
                json={
                    "items": [
                        {**template, "content": {**template["content"], "contentId": identity}}
                        for identity in ids
                    ]
                },
            )
        return original_provider.handle_request(request)

    def ai(request):
        payload = json.loads(request.content)
        stage = payload["systemInstruction"]["parts"][0]["text"].splitlines()[0]
        if stage == "interpret-v1":
            counts["interpret"] += 1
        if stage == "answer-v1":
            counts["answer"] += 1
            data = json.loads(payload["contents"][0]["parts"][0]["text"])
            assert [x["content"]["contentId"] for x in data["cards"]] == ids
            if counts["answer"] == 1:
                value = {"replyText": "partial", "recommendations": [{"contentId": ids[0], "reason": "one"}]}
                return httpx.Response(
                    200, json={"candidates": [{"content": {"parts": [{"text": json.dumps(value)}]}}]}
                )
        return original_ai.handle_request(request)

    app.state.provider_transport = httpx.MockTransport(provider)
    app.state.ai_transport = httpx.MockTransport(ai)
    try:
        response = client.post(
            f"/api/chat/v1/personas/{persona}/chat-requests",
            json={"text": "추천"},
            headers={**headers, "Idempotency-Key": str(uuid4())},
        )
        assert "event: done" in response.text
        assert "event: error" not in response.text
        assert counts == {"interpret": 1, "answer": 2}
        assert len(searches) == 1
        with psycopg.connect(url) as conn:
            saved = conn.execute("SELECT payload FROM chat.messages WHERE role='ASSISTANT'").fetchone()[0]
        assert [x["content"]["contentId"] for x in saved["recommendation"]["items"]] == ids
        assert saved["executionVersions"]["answer"]["attempts"] == 2
    finally:
        app.state.provider_transport, app.state.ai_transport = original_provider, original_ai


def test_zero_candidates_complete_with_empty_recommendation(flow):
    client, headers, _, _, result, searches = flow
    persona = create_custom(flow)
    result["recommendations"] = []
    result["replyText"] = "결과가 없습니다. 조건을 바꿔 주세요."
    response = client.post(
        f"/api/chat/v1/personas/{persona}/chat-requests",
        json={"text": "추천"},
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


@pytest.mark.parametrize("omit_recommendations", [False, True])
def test_chat_empty_recommendations_complete_and_restore_null(flow, omit_recommendations):
    client, headers, _, _, result, searches = flow
    persona = create_custom(flow)
    result["recommendations"] = None
    result["replyText"] = "안녕하세요"
    original = app.state.ai_transport
    answers = []

    def ai(request):
        response = original.handle_request(request)
        stage = json.loads(request.content)["systemInstruction"]["parts"][0]["text"].splitlines()[0]
        if stage == "answer-v1":
            answers.append(request)
            raw = response.json()
            value = json.loads(raw["candidates"][0]["content"]["parts"][0]["text"])
            value["recommendations"] = []
            if omit_recommendations:
                del value["recommendations"]
            raw["candidates"][0]["content"]["parts"][0]["text"] = json.dumps(value)
            return httpx.Response(200, json=raw)
        return response

    app.state.ai_transport = httpx.MockTransport(ai)
    try:
        response = client.post(
            f"/api/chat/v1/personas/{persona}/chat-requests",
            json={"text": "안녕"},
            headers={**headers, "Idempotency-Key": str(uuid4())},
        )
        assert "event: done" in response.text
        assert "event: result" not in response.text
        assert "event: error" not in response.text
        assert not searches
        assert len(answers) == 1
        chunks = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
        state = client.get(
            f"/api/chat/v1/chat-requests/{chunks[0]['chatRequestId']}", headers=headers
        ).json()["data"]["chatRequest"]
        assert state["status"] == "COMPLETED"
        assert state["assistantMessage"]["recommendation"] is None
        conversation = state["conversationId"]
        messages = client.get(f"/api/chat/v1/conversations/{conversation}/messages", headers=headers).json()[
            "data"
        ]["items"]
        assert next(item for item in messages if item["role"] == "ASSISTANT")["recommendation"] is None
    finally:
        app.state.ai_transport = original


def test_interpret_correction_logs_correlate_each_worker_request(flow, caplog):
    import logging

    client, headers, *_ = flow
    persona = create_custom(flow)
    original = app.state.ai_transport
    invalid = [True]

    def ai(request):
        payload = json.loads(request.content)
        if payload["systemInstruction"]["parts"][0]["text"].startswith("interpret-v1") and invalid[0]:
            invalid[0] = False
            value = {"intent": "RAG", "query": "search", "conditions": {"excludeWatched": []}}
            return httpx.Response(
                200, json={"candidates": [{"content": {"parts": [{"text": json.dumps(value)}]}}]}
            )
        return original.handle_request(request)

    app.state.ai_transport = httpx.MockTransport(ai)
    caplog.set_level(logging.INFO, logger="app.ai")
    caplog.clear()
    try:
        ids = []
        for trace in ["interpret-trace-first", "interpret-trace-second"]:
            response = client.post(
                f"/api/chat/v1/personas/{persona}/chat-requests",
                json={"text": "private-user-input"},
                headers={**headers, "X-Request-Id": trace, "Idempotency-Key": str(uuid4())},
            )
            assert "event: done" in response.text
            frames = [
                json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")
            ]
            identity = frames[0]["chatRequestId"]
            ids.append(identity)
            records = [json.loads(r.message) for r in caplog.records if r.name == "app.ai"]
            linked = [r for r in records if r["requestId"] == trace]
            assert linked
            assert all(r["chatRequestId"] == identity for r in linked)
            assert len([r for r in linked if r["stage"] == "interpret"]) == (
                2 if trace.endswith("first") else 1
            )
            assert len([r for r in linked if r["stage"] == "answer"]) == 1
        assert ids[0] != ids[1]
        assert "private-user-input" not in caplog.text
    finally:
        app.state.ai_transport = original
