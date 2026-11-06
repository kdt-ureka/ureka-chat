import json
from uuid import uuid4

import httpx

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
    for path, status, code in [
        ("/api/chat/v1/recommendations", 405, "COMMON_METHOD_NOT_ALLOWED"),
        ("/missing-contract-resource", 404, "COMMON_NOT_FOUND"),
    ]:
        r = client.get(path)
        assert r.status_code == status
        assert r.json().get("error", {}).get("code") == code, "DOC-HTTP-ERROR"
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
        json={"genreIds": GENRES[:2]},
        headers={**headers, "Idempotency-Key": str(uuid4())},
    )
    assert r.status_code == 400
    assert any(x["field"] == "genreIds" for x in r.json()["error"]["details"]), "DOC-FIELD-DETAIL"


def test_conditions_persist_and_clear(flow):
    client, headers, _, _, _, calls = flow
    assert recommend(flow, conditions={"maxRuntimeMinutes": 30, "genreIds": GENRES[:1]}).status_code == 201
    assert recommend(flow, conditions={"genreIds": []}).status_code == 201
    assert calls[-1]["conditions"] == {"maxRuntimeMinutes": 30, "genreIds": []}, "DOC-CONDITIONS"
    assert recommend(flow, finalOverrides={"maxRuntimeMinutes": 20}).status_code == 201
    assert calls[-1]["conditions"]["maxRuntimeMinutes"] == 20


def test_custom_chat_automatically_excludes_previous(flow):
    client, headers, _, _, _, calls = flow
    persona = create_custom(flow)
    for _ in range(3):
        r = client.post(
            f"/api/chat/v1/personas/{persona}/chat-requests",
            json={"text": "next"},
            headers={**headers, "Idempotency-Key": str(uuid4())},
        )
        assert "event: done" in r.text
    assert calls[-1]["excludedContentIds"] == [CONTENT], "DOC-PREVIOUS"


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
    persona = create_custom(flow)
    r = client.post(
        f"/api/chat/v1/personas/{persona}/chat-requests",
        json={"text": "store"},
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
    text = doc["components"]["schemas"]["ChatInput"]["properties"]["text"]
    assert text["minLength"] == 1 and text["maxLength"] == 2000, "DOC-INPUT-SCHEMA"
