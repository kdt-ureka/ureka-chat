import json
from uuid import uuid4

import httpx
import psycopg
import pytest

from app.main import app
from tests.integration.test_chat_flow import CONTENT, create_custom
from tests.integration.test_chat_flow import flow as flow_fixture
from tests.integration.test_persona_api import GENRES, SYSTEM

flow = flow_fixture


def recommend(flow, **extra):
    client, headers, *_ = flow
    return client.post(
        "/api/chat/v1/recommendations",
        json={"personaId": SYSTEM, "genreIds": GENRES, **extra},
        headers={**headers, "Idempotency-Key": str(uuid4())},
    )


def test_card_matches_docs(flow):
    r = recommend(flow)
    assert r.status_code == 201, "DOC-CARD"
    card = r.json()["data"]["recommendation"]["items"][0]
    assert set(card) == {"content", "reason", "watchProviders", "externalRating"}, "DOC-CARD"
    assert card["content"]["contentId"] == CONTENT
    assert card["externalRating"] is None


def test_expired_has_distinct_code(flow):
    client, _, token, *_ = flow
    r = client.get("/api/chat/v1/message-quota", headers={"Authorization": "Bearer " + token(exp=0)})
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "AUTH_TOKEN_EXPIRED", "DOC-EXPIRED"


def test_method_and_not_found_envelope(flow):
    client, *_ = flow
    for path, status, code, message in [
        ("/api/chat/v1/recommendations", 405, "COMMON_METHOD_NOT_ALLOWED", "지원하지 않는 요청입니다."),
        ("/missing-contract-resource", 404, "COMMON_NOT_FOUND", "찾을 수 없습니다"),
    ]:
        r = client.get(path)
        assert r.status_code == status
        assert r.json().get("error", {}).get("code") == code, "DOC-HTTP-ERROR"
        assert r.json()["error"]["message"] == message
        assert "requestId" in r.json()["meta"]


def test_internal_exception_is_500(flow, monkeypatch):
    import app.api.routes as routes

    async def broken(actor):
        raise RuntimeError("private-provider-detail")

    monkeypatch.setattr(routes, "list_personas", broken)
    client, headers, *_ = flow
    r = client.get("/api/chat/v1/personas", headers=headers)
    assert r.status_code == 500, "DOC-INTERNAL"
    assert r.json()["error"]["code"] == "INTERNAL_ERROR"
    assert "private-provider-detail" not in r.text


def test_input_has_safe_field_details(flow):
    client, headers, *_ = flow
    r = client.post(
        "/api/chat/v1/personas",
        json={"genreIds": None},
        headers={**headers, "Idempotency-Key": str(uuid4())},
    )
    assert r.status_code == 400
    assert any(x["field"] == "genreIds" for x in r.json()["error"]["details"]), "DOC-FIELD-DETAIL"


def test_conditions_persist_and_clear(flow):
    client, headers, _, _, result, calls = flow
    result["effectiveConditions"] = {"maxRuntimeMinutes": 30, "genreIds": GENRES[:1]}
    assert recommend(flow, conditions={"maxRuntimeMinutes": 30, "genreIds": GENRES[:1]}).status_code == 201
    assert recommend(flow, conditions={"genreIds": []}).status_code == 201
    assert calls[-1]["conditions"] == {"genreIds": GENRES}, "RAG-GENRE-SCREEN"
    assert calls[-1]["previousInterpretation"] is None, "AC-T4-NOTICE-RESTORE"
    assert recommend(flow, finalOverrides={"maxRuntimeMinutes": 20}).status_code == 201
    assert calls[-1]["finalOverrides"] == {"maxRuntimeMinutes": 20}
    assert "maxRuntimeMinutes" not in calls[-1]["conditions"]


def test_custom_chat_excludes_all_shown_items_in_selected_conversation(flow):
    client, headers, _, _, result, calls = flow
    create_custom(flow)
    conversation = None
    second = str(uuid4())
    result["availableContentIds"] = [CONTENT, second]
    for content_id in (CONTENT, second, None, None):
        result["recommendations"] = [{"contentId": content_id, "reason": "추천 이유"}] if content_id else []
        r = client.post(
            "/api/chat/v1/conversations/chat-requests",
            json={"conversationId": conversation, "text": "next"},
            headers={**headers, "Idempotency-Key": str(uuid4())},
        )
        assert "event: done" in r.text
        conversation = next(
            json.loads(line[6:])["conversationId"]
            for line in r.text.splitlines()
            if line.startswith("data: ")
        )
    assert calls[-1]["excludedContentIds"] == sorted([CONTENT, second]), "DOC-PREVIOUS"
    fresh = client.post(
        "/api/chat/v1/conversations/chat-requests",
        json={"conversationId": None, "text": "new conversation"},
        headers={**headers, "Idempotency-Key": str(uuid4())},
    )
    assert "event: done" in fresh.text
    assert calls[-1]["excludedContentIds"] == [], "CONVERSATION-RECOMMENDATION-ISOLATION"


def test_completed_genre_replay_ignores_catalog_outage(flow):
    client, headers, *_ = flow
    headers = {**headers, "Idempotency-Key": str(uuid4())}
    body = {"personaId": SYSTEM, "genreIds": GENRES}
    first = client.post("/api/chat/v1/recommendations", json=body, headers=headers)
    assert first.status_code == 201
    original = app.state.provider_transport
    app.state.provider_transport = httpx.MockTransport(lambda request: httpx.Response(503))
    try:
        replay = client.post("/api/chat/v1/recommendations", json=body, headers=headers)
        assert replay.status_code == 201, "DOC-REPLAY"
        assert replay.json()["data"] == first.json()["data"]
    finally:
        app.state.provider_transport = original


def test_completed_persona_replay_ignores_catalog_outage(flow):
    client, headers, *_ = flow
    headers = {**headers, "Idempotency-Key": str(uuid4())}
    body = {"genreIds": GENRES}
    first = client.post("/api/chat/v1/personas", json=body, headers=headers)
    assert first.status_code == 201
    original = app.state.provider_transport
    app.state.provider_transport = httpx.MockTransport(lambda request: httpx.Response(503))
    try:
        r = client.post("/api/chat/v1/personas", json=body, headers=headers)
        assert r.status_code == 201, "DOC-PERSONA-REPLAY"
    finally:
        app.state.provider_transport = original


def test_trace_survives_provider_call(flow):
    client, headers, _, _, _, calls = flow
    r = client.post(
        "/api/chat/v1/recommendations",
        json={"personaId": SYSTEM, "genreIds": GENRES},
        headers={**headers, "Idempotency-Key": str(uuid4()), "X-Request-Id": "docs-contract-trace"},
    )
    assert r.status_code == 201
    assert r.headers["X-Request-Id"] == r.json()["meta"]["requestId"] == "docs-contract-trace", "DOC-TRACE"
    assert calls[-1]["requestId"] == "docs-contract-trace"


def test_public_time_is_seoul(flow):
    r = recommend(flow)
    assert r.status_code == 201
    assert r.json()["data"]["recommendation"]["createdAt"].endswith("+09:00"), "DOC-TIME"


def test_openapi_documents_real_responses(flow):
    client, *_ = flow
    d = client.get("/openapi.json").json()
    r = d["paths"]["/api/chat/v1/recommendations"]["post"]["responses"]
    assert "201" in r and "400" in r and "422" not in r, "DOC-OPENAPI"
    assert r["201"]["content"]["application/json"]["schema"].get("$ref")
    c = d["components"]["schemas"]["Conditions"]["properties"]["maxRuntimeMinutes"]
    assert "null" not in json.dumps(c), "DOC-NULL-SCHEMA"


def test_failed_genre_replay_preserves_ai_error(flow):
    client, headers, *_ = flow
    original = app.state.provider_transport
    headers = {**headers, "Idempotency-Key": str(uuid4())}
    body = {"personaId": SYSTEM, "genreIds": GENRES}

    def unavailable(request):
        if request.url.path == "/internal/v1/recommendations":
            return httpx.Response(500)
        return original.handle_request(request)

    app.state.provider_transport = httpx.MockTransport(unavailable)
    try:
        first = client.post("/api/chat/v1/recommendations", json=body, headers=headers)
        assert first.status_code == 502
        replay = client.post("/api/chat/v1/recommendations", json=body, headers=headers)
        assert replay.status_code == first.status_code, "DOC-FAILED-REPLAY"
        assert replay.json()["error"] == first.json()["error"]
    finally:
        app.state.provider_transport = original


def test_old_stored_card_is_read_in_documented_shape(flow):
    import psycopg

    client, headers, _, url, *_ = flow
    create_custom(flow)
    r = client.post(
        "/api/chat/v1/conversations/chat-requests",
        json={"conversationId": None, "text": "store"},
        headers={**headers, "Idempotency-Key": str(uuid4())},
    )
    assert "event: done" in r.text
    accepted = json.loads(next(line[6:] for line in r.text.splitlines() if line.startswith("data: ")))
    conversation = accepted["conversationId"]
    with psycopg.connect(url) as conn:
        row = conn.execute(
            "SELECT message_id,payload FROM chat.messages WHERE conversation_id=%s AND role='ASSISTANT'",
            (conversation,),
        ).fetchone()
        payload = row[1]
        card = payload["recommendation"]["items"][0]
        payload["recommendation"]["items"] = [
            {**card["content"], "reason": card["reason"], "watchProviders": card["watchProviders"]}
        ]
        conn.execute(
            "UPDATE chat.messages SET payload=%s::jsonb WHERE message_id=%s", (json.dumps(payload), row[0])
        )
    response = client.get(f"/api/chat/v1/conversations/{conversation}/messages", headers=headers)
    assert response.status_code == 200, "DOC-STORED-CARD"
    card = response.json()["data"]["items"][0]["recommendation"]["items"][0]
    assert card["content"]["contentId"] == CONTENT
    assert "externalRating" in card


def test_openapi_documents_input_requirements(flow):
    client, *_ = flow
    doc = client.get("/openapi.json").json()
    parameters = doc["paths"]["/api/chat/v1/recommendations"]["post"]["parameters"]
    key = next(p for p in parameters if p["name"] == "idempotency-key")
    assert key["required"] is True and key["schema"].get("format") == "uuid", "DOC-INPUT-SCHEMA"
    text = doc["components"]["schemas"]["ConversationChatInput"]["properties"]["text"]
    assert text["minLength"] == 1 and text["maxLength"] == 2000, "DOC-INPUT-SCHEMA"


@pytest.mark.parametrize("failure", ["expired", "recovered"])
def test_worker_timeout_message_sse_state_and_replay(flow, monkeypatch, failure):
    from datetime import datetime, timedelta, timezone

    import app.worker as worker

    client, headers, *_ = flow
    create_custom(flow)
    original_claim = worker.claim

    async def failed_claim():
        job = await original_claim()
        if job:
            if failure == "expired":
                job["deadline"] = datetime.now(timezone.utc) - timedelta(seconds=1)
            else:
                job["recovered"] = True
        return job

    monkeypatch.setattr(worker, "claim", failed_claim)
    headers = {**headers, "Idempotency-Key": str(uuid4())}
    path = "/api/chat/v1/conversations/chat-requests"
    response = client.post(path, json={"conversationId": None, "text": "timeout"}, headers=headers)
    assert "event: error" in response.text and "event: done" not in response.text
    events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    error = events[-1]
    assert error["code"] == "AI_TIMEOUT"
    assert error["message"] == "AI 응답이 지연되고 있습니다", "DOC-WORKER-MESSAGE"
    assert error["quotaCharged"] is True
    identity = events[0]["chatRequestId"]
    state_path = "/api/chat/v1/chat-requests/" + identity
    state = client.get(state_path, headers=headers).json()["data"]["chatRequest"]
    assert state["error"] == {"code": "AI_TIMEOUT", "message": "AI 응답이 지연되고 있습니다"}
    replay = client.post(path, json={"conversationId": None, "text": "timeout"}, headers=headers)
    assert replay.json()["data"]["chatRequest"]["status"] == "FAILED"
    assert client.get(state_path, headers=headers).json()["data"]["chatRequest"]["error"] == state["error"]
    assert client.get("/api/chat/v1/message-quota", headers=headers).json()["data"]["chatQuota"]["used"] == 1


def test_empty_onboarding_creates_once_without_ai_and_can_chat(flow):
    client, headers, _, _, result, calls = flow
    path = "/api/chat/v1/personas"
    create_headers = {**headers, "Idempotency-Key": str(uuid4())}
    body = {"genreIds": [], "ottProviderIds": [], "countryCodes": []}
    created = client.post(path, json=body, headers=create_headers)
    assert created.status_code == 201
    persona = created.json()["data"]["persona"]
    assert persona["type"] == "CUSTOM"
    assert persona["name"] == "유레카"
    assert persona["preferences"] == {**body, "eraIds": []}
    replay = client.post(path, json={"genreIds": []}, headers=create_headers)
    assert replay.json()["data"]["persona"] == persona
    again = client.post(path, json=body, headers={**headers, "Idempotency-Key": str(uuid4())})
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "PERSONA_CUSTOM_EXISTS"
    assert client.get(path, headers=headers).json()["data"]["customPersona"] == persona
    assert app.state.test_ai_calls == []
    result["recommendations"] = [{"contentId": CONTENT, "reason": "추천 이유"}]
    response = client.post(
        "/api/chat/v1/conversations/chat-requests",
        json={"conversationId": None, "text": "영화 추천해 줘"},
        headers={**headers, "Idempotency-Key": str(uuid4())},
    )
    assert "event: done" in response.text
    assert calls[-1]["preferences"]["genreIds"] == []


@pytest.mark.parametrize("count", [1, 2])
def test_short_genre_selection_and_clear(flow, count):
    client, headers, *_ = flow
    path = "/api/chat/v1/personas"
    response = client.post(
        path, json={"genreIds": GENRES[:count]}, headers={**headers, "Idempotency-Key": str(uuid4())}
    )
    assert response.status_code == 201
    persona = response.json()["data"]["persona"]
    assert persona["preferences"]["genreIds"] == GENRES[:count]
    for genres in ([], GENRES[:1], GENRES[:2]):
        updated = client.patch(
            f"{path}/{persona['personaId']}",
            json={"preferences": {"genreIds": genres, "ottProviderIds": []}},
            headers=headers,
        )
        assert updated.status_code == 200
        assert updated.json()["data"]["persona"]["preferences"]["genreIds"] == genres
        assert updated.json()["data"]["persona"]["name"] == persona["name"]
    assert len(app.state.test_ai_calls) == 1


@pytest.mark.parametrize(
    "field,catalog,key",
    [
        ("ottProviderIds", "otts", "ottProviderId"),
        ("eraIds", "eras", "id"),
        ("countryCodes", "countries", "code"),
    ],
)
def test_non_genre_preference_still_uses_ai(flow, field, catalog, key):
    client, headers, _, _, result, _ = flow
    value = "KR" if field == "countryCodes" else str(uuid4())
    result["catalogOverrides"] = {catalog: [{key: value}]}
    response = client.post(
        "/api/chat/v1/personas",
        json={"genreIds": [], field: [value]},
        headers={**headers, "Idempotency-Key": str(uuid4())},
    )
    assert response.status_code == 201
    assert len(app.state.test_ai_calls) == 1


def test_ignored_content_is_excluded_until_expiry(flow):
    client, headers, token, url, result, calls = flow
    create_custom(flow)
    result["recommendations"] = []

    def excluded():
        response = client.post(
            "/api/chat/v1/conversations/chat-requests",
            json={"conversationId": None, "text": "new conversation"},
            headers={**headers, "Idempotency-Key": str(uuid4())},
        )
        assert "event: done" in response.text
        return calls[-1]["excludedContentIds"]

    assert excluded() == []
    path = f"/api/chat/v1/users/me/ignored-contents/{CONTENT}"
    assert client.put(path, headers=headers).status_code == 200
    assert excluded() == [CONTENT], "REC-007-CHAT"
    assert recommend(flow, conditions={}).status_code == 201
    assert calls[-1]["excludedContentIds"] == [CONTENT], "REC-007-GENRE"
    other = str(uuid4())
    other_headers = {"Authorization": "Bearer " + token(sub=other, actor_id=other)}
    assert recommend((client, other_headers), conditions={}).status_code == 201
    assert calls[-1]["excludedContentIds"] == [], "REC-007-OTHER-USER"
    with psycopg.connect(url) as conn:
        conn.execute(
            "UPDATE chat.ignored_contents SET created_at=now() - interval '4 months', "
            "expires_at=now() - interval '1 month'"
        )
    assert excluded() == [], "REC-007-EXPIRED"
