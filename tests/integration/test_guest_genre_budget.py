import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import httpx
import psycopg
import pytest

from app.adapters.auth import actor_from_token
from app.api import chat_routes
from app.main import app
from app.schemas.chat import ConversationChatInput
from app.services import usage
from app.services.chat import accept_chat
from app.worker import run_once
from tests.integration.test_chat_flow import GENRES, SYSTEM, create_custom, flow  # noqa: F401
from tests.rag_fixtures import rag_response


@pytest.fixture
def budget(flow, monkeypatch):  # noqa: F811
    # Exercise historical quota accounting independently of recommendation access policy.
    monkeypatch.setattr("app.services.recommendations.require_recommendation_member", lambda actor: None)
    with psycopg.connect(flow[3]) as conn:
        conn.execute("TRUNCATE chat.guest_genre_budget, chat.paid_call_rejections")
        conn.execute("UPDATE chat.paid_call_control SET paused=false")
    yield flow
    with psycopg.connect(flow[3]) as conn:
        conn.execute("UPDATE chat.paid_call_control SET paused=false")


def guest_headers(token):
    actor = str(uuid4())
    return {"Authorization": "Bearer " + token("GUEST", sub=actor, actor_id=actor)}


def submit(client, headers, key=None):
    return client.post(
        "/api/chat/v1/recommendations",
        json={"personaId": SYSTEM, "genreIds": GENRES},
        headers={**headers, "Idempotency-Key": key or str(uuid4())},
    )


def count(url):
    with psycopg.connect(url) as conn:
        return conn.execute("SELECT coalesce(sum(used_count),0) FROM chat.guest_genre_budget").fetchone()[0]


def test_shared_budget_boundary(budget, monkeypatch):
    client, member, token, url, _, calls = budget

    class Clock(datetime):
        current = datetime(2026, 11, 23, 14, 59, 59, tzinfo=timezone.utc)

        @classmethod
        def now(cls, tz=None):
            return cls.current.astimezone(tz)

    monkeypatch.setattr(usage, "datetime", Clock)
    with psycopg.connect(url) as conn:
        conn.execute("INSERT INTO chat.guest_genre_budget VALUES ('2026-11-23',199)")
    with ThreadPoolExecutor(max_workers=2) as pool:
        requests = [pool.submit(submit, client, guest_headers(token)) for _ in range(2)]
        results = [request.result() for request in requests]
    marker = "AC-T1-SHARED-BOUNDARY"
    assert sorted(r.status_code for r in results) == [201, 429], marker
    assert count(url) == 200 and len(calls) == 1, marker
    assert submit(client, member).status_code == 201 and count(url) == 200, marker
    Clock.current = datetime(2026, 11, 23, 15, 0, tzinfo=timezone.utc)
    assert submit(client, guest_headers(token)).status_code == 201 and count(url) == 201, marker


def test_budget_idempotency_and_transaction(budget, monkeypatch):
    client, _, token, url, result, calls = budget
    headers = guest_headers(token)
    key = str(uuid4())
    marker = "AC-T2-QUOTA-TRANSACTION"
    first = submit(client, headers, key)
    replay = submit(client, headers, key)
    assert first.status_code == replay.status_code == 201, marker
    assert first.json()["data"] == replay.json()["data"] and count(url) == len(calls) == 1, marker
    result.pop("recommendations")
    assert submit(client, headers).status_code == 502 and count(url) == 2, marker
    monkeypatch.setenv("GUEST_GENRE_DAILY_LIMIT", "2")
    usage.get_settings.cache_clear()
    try:
        blocked = submit(client, headers)
        assert blocked.status_code == 429 and count(url) == 2 and len(calls) == 2, marker
        with psycopg.connect(url) as conn:
            used = conn.execute("SELECT sum(used_count) FROM chat.daily_message_usage").fetchone()[0]
        assert used == 2, marker
    finally:
        usage.get_settings.cache_clear()

    class Tomorrow(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(days=1)

    monkeypatch.setattr(usage, "datetime", Tomorrow)
    replay = submit(client, headers, key)
    assert replay.status_code == 201 and count(url) == len(calls) == 2, marker


def test_distinct_budget_errors(budget):
    client, member, token, url, _, calls = budget
    guest = guest_headers(token)
    marker = "AC-T3-NO-PAID-CALL"
    for _ in range(3):
        assert submit(client, guest).status_code == 201, marker
    assert submit(client, guest).json()["error"]["code"] == "CHAT_DAILY_LIMIT_EXCEEDED", marker
    with psycopg.connect(url) as conn:
        conn.execute("UPDATE chat.guest_genre_budget SET used_count=200")
    assert (
        submit(client, guest_headers(token)).json()["error"]["code"] == "CHAT_GUEST_DAILY_LIMIT_EXCEEDED"
    ), marker
    with psycopg.connect(url) as conn:
        conn.execute("ALTER TABLE chat.guest_genre_budget RENAME TO unavailable_test_budget")
    try:
        response = submit(client, guest_headers(token))
        assert response.status_code == 503 and response.json()["error"]["code"] == (
            "CHAT_PAID_CALL_STORE_UNAVAILABLE"
        ), marker
        assert len(calls) == 3, marker
        assert submit(client, member).status_code == 201, marker
    finally:
        with psycopg.connect(url) as conn:
            conn.execute("ALTER TABLE chat.unavailable_test_budget RENAME TO guest_genre_budget")


def test_shared_stop_at_paid_boundaries(api):
    client, member, token, url = api
    with psycopg.connect(url) as conn:
        conn.execute("TRUNCATE chat.guest_genre_budget")
    create_custom(api)
    actor = asyncio.run(actor_from_token(member["Authorization"]))
    accepted, _ = asyncio.run(
        accept_chat(actor, ConversationChatInput(conversationId=None, text="추천해 줘"), str(uuid4()))
    )
    with psycopg.connect(url) as conn:
        conn.execute("UPDATE chat.paid_call_control SET paused=true")
    marker = "AC-T4-PAID-STOP"
    try:
        assert asyncio.run(run_once(app)), marker
        status = client.get(f"/api/chat/v1/chat-requests/{accepted['chatRequestId']}", headers=member)
        state = status.json()["data"]["chatRequest"]
        assert state["status"] == "FAILED" and state["quotaCharged"], marker
        assert state["error"]["code"] == "CHAT_PAID_CALLS_PAUSED", marker
        blocked = submit(client, member)
        assert blocked.json()["error"]["code"] == "CHAT_PAID_CALLS_PAUSED", marker
        other = {"Authorization": "Bearer " + token(sub=str(uuid4()), actor_id=str(uuid4()))}
        new_persona = client.post(
            "/api/chat/v1/personas",
            headers={**other, "Idempotency-Key": str(uuid4())},
            json={"genreIds": GENRES},
        )
        assert new_persona.json()["error"]["code"] == "CHAT_PAID_CALLS_PAUSED", marker
    finally:
        with psycopg.connect(url) as conn:
            conn.execute("UPDATE chat.paid_call_control SET paused=false")

    original = app.state.provider_transport
    paid_calls = []

    def transport(request):
        if request.url.path != "/internal/v1/recommendations":
            return original.handle_request(request)
        paid_calls.append(request)
        with psycopg.connect(url) as conn:
            conn.execute("UPDATE chat.paid_call_control SET paused=true")
        return httpx.Response(200, json=rag_response())

    app.state.provider_transport = httpx.MockTransport(transport)
    try:
        key = str(uuid4())
        assert submit(client, member, key).status_code == 201, marker
        assert submit(client, member, key).status_code == 201, marker
        assert submit(client, member).json()["error"]["code"] == "CHAT_PAID_CALLS_PAUSED", marker
        assert len(paid_calls) == 1, marker
        with psycopg.connect(url) as conn:
            conn.execute("DELETE FROM chat.paid_call_control")
        assert submit(client, member).json()["error"]["code"] == "CHAT_PAID_CALL_STORE_UNAVAILABLE", marker
        assert len(paid_calls) == 1, marker
    finally:
        app.state.provider_transport = original
        with psycopg.connect(url) as conn:
            conn.execute(
                "INSERT INTO chat.paid_call_control VALUES (true,false) "
                "ON CONFLICT (singleton) DO UPDATE SET paused=false"
            )


def test_guest_budget_metrics(budget):
    client, _, token, url, *_ = budget
    marker = "AC-T5-BUDGET-METRICS"
    assert submit(client, guest_headers(token)).status_code == 201, marker
    guest = guest_headers(token)
    with psycopg.connect(url) as conn:
        conn.execute("UPDATE chat.guest_genre_budget SET used_count=200")
    assert submit(client, guest).status_code == 429, marker
    with psycopg.connect(url) as conn:
        conn.execute("UPDATE chat.guest_genre_budget SET used_count=1")
    assert client.get("/internal/v1/metrics").status_code == 401, marker
    response = client.get("/internal/v1/metrics", headers={"Authorization": "Bearer metrics-test-token"})
    assert response.status_code == 200 and "chat_guest_genre_daily_used 1\n" in response.text, marker
    assert "chat_guest_genre_daily_limit 200\n" in response.text, marker
    assert 'chat_paid_call_rejections_total{reason="guest_limit"} 1\n' in response.text, marker


@pytest.mark.parametrize(
    ("code", "control_sql"),
    [
        ("CHAT_PAID_CALLS_PAUSED", "UPDATE chat.paid_call_control SET paused=true"),
        ("CHAT_PAID_CALL_STORE_UNAVAILABLE", "DELETE FROM chat.paid_call_control"),
    ],
)
def test_paid_call_error_matches_sse_and_status(api, monkeypatch, code, control_sql):
    client, member, _, url = api
    create_custom(api)
    path = "/api/chat/v1/conversations/chat-requests"
    original_state = chat_routes.request_state
    original_transport = app.state.provider_transport
    paid_calls = []
    processed = False
    marker = "AC-T6-SSE-STATUS-ERROR"

    def transport(request):
        if request.url.path == "/internal/v1/recommendations":
            paid_calls.append(request)
        return original_transport.handle_request(request)

    async def state_after_worker(actor, identity):
        nonlocal processed
        if not processed:
            processed = True
            with psycopg.connect(url) as conn:
                conn.execute(control_sql)
            assert await run_once(app), marker
        return await original_state(actor, identity)

    monkeypatch.setattr(chat_routes, "request_state", state_after_worker)
    app.state.provider_transport = httpx.MockTransport(transport)

    def send():
        return client.post(
            path,
            headers={**member, "Idempotency-Key": str(uuid4())},
            json={"conversationId": None, "text": "영화 추천해 줘"},
        )

    try:
        response = send()
        assert response.status_code == 200, marker
        events = {}
        for block in response.text.strip().split("\n\n"):
            lines = block.splitlines()
            name = next((line[7:] for line in lines if line.startswith("event: ")), None)
            if name:
                events[name] = json.loads(next(line[6:] for line in lines if line.startswith("data: ")))
        assert set(events) == {"accepted", "error"}, marker
        identity = events["accepted"]["chatRequestId"]
        error_event = events["error"]
        recovered = client.get(f"/api/chat/v1/chat-requests/{identity}", headers=member)
        state = recovered.json()["data"]["chatRequest"]
        assert recovered.status_code == 200 and state["status"] == "FAILED", marker
        assert error_event == {"chatRequestId": identity, **state["error"], "quotaCharged": True}, marker
        assert state["error"]["code"] == code and state["quotaCharged"] is True, marker

        rejected = send()
        assert rejected.status_code == 503 and rejected.json()["error"]["code"] == code, marker
        assert "quotaCharged" not in rejected.json() and not paid_calls, marker
        quota = client.get("/api/chat/v1/message-quota", headers=member).json()["data"]["chatQuota"]
        assert quota["used"] == 1, marker
    finally:
        app.state.provider_transport = original_transport
        with psycopg.connect(url) as conn:
            conn.execute(
                "INSERT INTO chat.paid_call_control VALUES (true,false) "
                "ON CONFLICT (singleton) DO UPDATE SET paused=false"
            )
