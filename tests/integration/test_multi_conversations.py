from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from fastapi import Request

from tests.integration.test_persona_api import GENRES

BASE = "/api/chat/v1/conversations"
SEND = f"{BASE}/chat-requests"


@pytest.fixture
def conversation_api(api, monkeypatch):
    client, headers, token, url = api

    async def disconnected(_request):
        return True

    monkeypatch.setattr(Request, "is_disconnected", disconnected)
    response = client.post(
        "/api/chat/v1/personas",
        headers={**headers, "Idempotency-Key": str(uuid4())},
        json={"genreIds": GENRES},
    )
    assert response.status_code == 201, response.text
    return client, headers, token, url


def send(client, headers, conversation=None, *, key=None, text="영화 추천"):
    return client.post(
        SEND,
        headers={**headers, "Idempotency-Key": key or str(uuid4())},
        json={"conversationId": conversation, "text": text},
    )


def current(client, headers):
    return client.get(BASE, headers=headers).json()["data"]


def mark_finished(url, status, identity):
    with psycopg.connect(url) as conn:
        assistant = None
        if status == "COMPLETED":
            assistant = uuid4()
            conn.execute(
                "INSERT INTO chat.messages(message_id,conversation_id,sequence_no,role,content,status,completed_at) "
                "SELECT %s,conversation_id,2,'ASSISTANT','완료','COMPLETED',now() "
                "FROM chat.chat_requests WHERE chat_request_id=%s",
                (assistant, identity),
            )
        conn.execute(
            "UPDATE chat.chat_requests SET assistant_message_id=%s,status=%s,completed_at=now(),"
            "error_code=%s WHERE chat_request_id=%s",
            (assistant, status, "AI_TIMEOUT" if status == "FAILED" else None, identity),
        )


def test_first_accepted_loss_replay(conversation_api):
    client, headers, _, url = conversation_api
    key = str(uuid4())
    assert send(client, headers, key=key).status_code == 200
    with psycopg.connect(url) as conn:
        request, conversation = conn.execute(
            "SELECT chat_request_id,conversation_id FROM chat.chat_requests"
        ).fetchone()
    for status in ("PROCESSING", "COMPLETED", "FAILED"):
        if status != "PROCESSING":
            mark_finished(url, status, request)
        replay = send(client, headers, key=key)
        assert replay.status_code == 200, "CONVERSATION-ACCEPTED-LOSS"
        assert replay.json()["data"]["chatRequest"] == {
            "chatRequestId": str(request),
            "conversationId": str(conversation),
            "status": status,
        }, "CONVERSATION-ACCEPTED-LOSS"
    assert client.get(f"{BASE}/{conversation}", headers=headers).status_code == 200
    assert current(client, headers)["conversationCount"] == 1
    with psycopg.connect(url) as conn:
        assert conn.execute("SELECT used_count FROM chat.daily_message_usage").fetchone() == (1,)


def test_concurrent_creation_at_limit(conversation_api):
    client, headers, _, url = conversation_api
    for index in range(9):
        assert send(client, headers, text=f"추천 {index}").status_code == 200
    gate = Barrier(2)

    def new():
        gate.wait(timeout=5)
        return send(client, headers)

    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.submit(new), pool.submit(new)
        assert sorted((a.result().status_code, b.result().status_code)) == [200, 409], "CONVERSATION-CAP-RACE"
    assert current(client, headers)["conversationCount"] == 10
    with psycopg.connect(url) as conn:
        assert conn.execute("SELECT used_count FROM chat.daily_message_usage").fetchone() == (10,)


def test_parallel_conversation_context(conversation_api):
    client, headers, _, url = conversation_api
    assert send(client, headers, text="첫 대화").status_code == 200
    first = current(client, headers)["items"][0]["conversationId"]
    assert send(client, headers, first).status_code == 409, "CONVERSATION-PARALLEL-ACCEPT"
    assert send(client, headers, text="둘째 대화").status_code == 200, "CONVERSATION-PARALLEL-ACCEPT"
    with psycopg.connect(url) as conn:
        assert conn.execute(
            "SELECT count(DISTINCT conversation_id) FROM chat.chat_requests WHERE status='PROCESSING'"
        ).fetchone() == (2,)
        assert conn.execute("SELECT used_count FROM chat.daily_message_usage").fetchone() == (2,)


def test_conversation_title_and_ownership(conversation_api):
    client, headers, token, _ = conversation_api
    assert send(client, headers, text="영화\n추천").status_code == 200
    item = current(client, headers)["items"][0]
    assert item["title"] == "영화 추천"
    path = f"{BASE}/{item['conversationId']}"
    invalid = client.patch(path, json={"title": "가" * 61}, headers=headers)
    assert invalid.status_code == 400, "CONVERSATION-TITLE-BOUNDARY"
    rename = client.patch(path, json={"title": "  주말 영화  "}, headers=headers)
    assert rename.status_code == 200
    assert rename.json()["data"]["conversation"] == {**item, "title": "주말 영화"}
    other = {"Authorization": "Bearer " + token(sub=str(uuid4()), actor_id=str(uuid4()))}
    assert client.get(path, headers=other).status_code == 404
    assert client.patch(path, json={"title": "다른 회원"}, headers=other).status_code == 404


def test_delete_and_retry_first_message(conversation_api):
    client, headers, _, url = conversation_api
    key = str(uuid4())
    assert send(client, headers, key=key).status_code == 200
    first = current(client, headers)["items"][0]["conversationId"]
    with psycopg.connect(url) as conn:
        identity = conn.execute(
            "SELECT chat_request_id FROM chat.chat_requests WHERE conversation_id=%s", (first,)
        ).fetchone()[0]
    mark_finished(url, "FAILED", identity)
    for n in range(9):
        assert send(client, headers, text=f"추천 {n}").status_code == 200
    assert client.delete(f"{BASE}/{first}", headers=headers).status_code == 204
    assert send(client, headers, key=key).status_code == 404, "CONVERSATION-DELETED-REPLAY"
    assert current(client, headers)["conversationCount"] == 9
    assert send(client, headers).status_code == 200
    assert current(client, headers)["conversationCount"] == 10
    with psycopg.connect(url) as conn:
        assert conn.execute(
            "SELECT status FROM chat.idempotency_keys WHERE scope_conversation_id=%s", (first,)
        ).fetchone() == ("INVALIDATED",), "CONVERSATION-DELETED-REPLAY"
        assert conn.execute("SELECT used_count FROM chat.daily_message_usage").fetchone() == (11,)


def test_legacy_mutations_disabled(conversation_api):
    client, headers, _, _ = conversation_api
    assert send(client, headers).status_code == 200
    item = current(client, headers)["items"][0]
    old = f"/api/chat/v1/personas/{item['conversationId']}"
    assert client.delete(old + "/conversation", headers=headers).status_code == 404, (
        "CONVERSATION-LEGACY-DELETE"
    )
    old = f"/api/chat/v1/personas/{item['personaId']}"
    assert client.post(old + "/chat-requests", headers=headers, json={"text": "추천"}).status_code == 404
    assert current(client, headers)["conversationCount"] == 1


def test_upgrade_preserves_existing_conversation(conversation_api):
    client, headers, _, url = conversation_api
    assert send(client, headers, text="영화\n추천").status_code == 200
    item = current(client, headers)["items"][0]
    path = f"{BASE}/{item['conversationId']}"
    before = client.get(path + "/messages", headers=headers).json()["data"]
    config = Config("alembic.ini")
    command.downgrade(config, "0004_rating_eligibility")
    command.upgrade(config, "head")
    assert current(client, headers)["items"] == [item], "CONVERSATION-MIGRATION-PRESERVATION"
    assert client.get(path + "/messages", headers=headers).json()["data"] == before
