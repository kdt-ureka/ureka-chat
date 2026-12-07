import asyncio
import json
from datetime import UTC, datetime
from uuid import UUID, uuid4

import psycopg
import pytest
from sqlalchemy.exc import DBAPIError

from app.adapters.auth import actor_from_token
from app.api import chat_routes
from app.config import get_settings
from app.errors import DomainError
from app.main import app
from app.schemas.chat import ConversationChatInput
from app.services.chat import accept_chat
from app.sqs import publish_once
from app.worker import claim, maintain_sqs, receive_once
from tests.integration.test_chat_flow import create_custom, flow  # noqa: F401


class TestQueue:
    __test__ = False

    def __init__(self):
        self.messages = []
        self.deleted = []
        self.fail = False

    async def send(self, identity):
        if self.fail:
            raise OSError("queue unavailable")
        self.messages.append(
            {
                "Body": json.dumps(
                    {
                        "eventVersion": 1,
                        "chatRequestId": identity,
                        "enqueuedAt": datetime.now(UTC).isoformat(),
                    }
                ),
                "ReceiptHandle": "receipt",
            }
        )

    async def receive(self):
        return self.messages.pop(0) if self.messages else None

    async def delete(self, receipt):
        self.deleted.append(receipt)


def enqueue(flow, monkeypatch):  # noqa: F811
    monkeypatch.setattr(app.state, "run_worker_once", None, raising=False)
    client, headers, _, _, _, _ = flow
    create_custom(flow)
    monkeypatch.setattr(get_settings(), "chat_worker_mode", "sqs")
    actor = asyncio.run(actor_from_token(headers["Authorization"]))
    key = str(uuid4())
    body = ConversationChatInput(conversationId=None, text="추천해 줘")
    result, replay = asyncio.run(accept_chat(actor, body, key, app=app))
    assert not replay
    original, replay = asyncio.run(accept_chat(actor, body, key, app=app))
    assert replay
    assert original["chatRequest"] == {
        "chatRequestId": result["chatRequestId"],
        "conversationId": result["conversationId"],
        "status": "PROCESSING",
    }
    followup = ConversationChatInput(conversationId=result["conversationId"], text="다른 추천")
    with pytest.raises(DomainError) as exc:
        asyncio.run(accept_chat(actor, followup, str(uuid4()), app=app))
    assert exc.value.status == 409
    assert exc.value.code == "CHAT_REQUEST_IN_PROGRESS"
    with psycopg.connect(flow[3]) as conn:
        assert conn.execute("SELECT count(*) FROM chat.chat_outbox").fetchone()[0] == 1
    quota = client.get("/api/chat/v1/message-quota", headers=headers).json()["data"]
    assert quota["chatQuota"]["used"] == 1
    return client, headers, result["chatRequestId"]


def test_sqs_delivery_and_duplicate(flow, monkeypatch):  # noqa: F811
    client, headers, identity = enqueue(flow, monkeypatch)
    queue = TestQueue()
    assert asyncio.run(publish_once(queue))
    assert not asyncio.run(publish_once(queue))
    queue.messages.append(queue.messages[0].copy())
    asyncio.run(receive_once(app, queue))
    asyncio.run(receive_once(app, queue))
    state = client.get(f"/api/chat/v1/chat-requests/{identity}", headers=headers).json()["data"]
    assert state["chatRequest"]["status"] == "COMPLETED"
    assert len(flow[-1]) == 1
    assert queue.deleted == ["receipt", "receipt"]


def test_outbox_retry_and_maintenance_expiry(flow, monkeypatch):  # noqa: F811
    client, headers, identity = enqueue(flow, monkeypatch)
    queue = TestQueue()
    queue.fail = True
    assert asyncio.run(publish_once(queue))
    with psycopg.connect(flow[3]) as conn:
        assert conn.execute("SELECT attempts FROM chat.chat_outbox").fetchone()[0] == 1
        conn.execute(
            "UPDATE chat.chat_requests SET created_at=clock_timestamp()-interval '16 seconds', processing_deadline_at=clock_timestamp()-interval '1 second'"
        )
    assert not asyncio.run(publish_once(queue))
    asyncio.run(maintain_sqs())
    state = client.get(f"/api/chat/v1/chat-requests/{identity}", headers=headers).json()["data"][
        "chatRequest"
    ]
    assert state["status"] == "FAILED"
    assert state["error"]["code"] == "AI_TIMEOUT"
    assert not flow[-1]
    with psycopg.connect(flow[3]) as conn:
        assert conn.execute("SELECT expired_at IS NOT NULL FROM chat.chat_outbox").fetchone()[0]


def test_invalid_message_retained_missing_request_deleted(flow):  # noqa: F811
    queue = TestQueue()
    queue.messages.append({"Body": "{}", "ReceiptHandle": "invalid"})
    asyncio.run(queue.send(str(uuid4())))
    asyncio.run(receive_once(app, queue))
    asyncio.run(receive_once(app, queue))
    assert queue.deleted == ["receipt"]
    assert not flow[-1]


def test_outbox_and_request_roll_back_together(flow, monkeypatch):  # noqa: F811
    client, headers, _, url, _, _ = flow
    create_custom(flow)
    monkeypatch.setattr(get_settings(), "chat_worker_mode", "sqs")
    with psycopg.connect(url) as conn:
        conn.execute("ALTER TABLE chat.chat_outbox ADD CONSTRAINT reject_outbox CHECK (false)")
    try:
        response = client.post(
            "/api/chat/v1/conversations/chat-requests",
            headers={**headers, "Idempotency-Key": str(uuid4())},
            json={"conversationId": None, "text": "추천해 줘"},
        )
        assert response.status_code in {500, 503}
        with psycopg.connect(url) as conn:
            assert conn.execute("SELECT count(*) FROM chat.chat_requests").fetchone()[0] == 0
            assert conn.execute("SELECT count(*) FROM chat.chat_outbox").fetchone()[0] == 0
            assert conn.execute("SELECT count(*) FROM chat.conversations").fetchone()[0] == 0
        quota = client.get("/api/chat/v1/message-quota", headers=headers).json()["data"]
        assert quota["chatQuota"]["used"] == 0
    finally:
        with psycopg.connect(url) as conn:
            conn.execute("ALTER TABLE chat.chat_outbox DROP CONSTRAINT reject_outbox")


def expire_request(url, identity):
    with psycopg.connect(url) as conn:
        conn.execute(
            "UPDATE chat.chat_requests SET created_at=clock_timestamp()-interval '16 seconds', "
            "processing_deadline_at=clock_timestamp()-interval '1 second', "
            "lease_until=CASE WHEN lease_owner IS NOT NULL THEN clock_timestamp()-interval '1 second' END "
            "WHERE chat_request_id=%s",
            (identity,),
        )


def test_published_message_lost_expires_in_sse_and_get(flow, monkeypatch):  # noqa: F811
    client, headers, _, url, _, calls = flow
    create_custom(flow)
    monkeypatch.setattr(app.state, "run_worker_once", None, raising=False)
    monkeypatch.setattr(get_settings(), "chat_worker_mode", "sqs")
    queue = TestQueue()
    request_ids = []
    original_state = chat_routes.request_state

    async def advance_after_accept(actor, identity):
        state = await original_state(actor, identity)
        if not request_ids:
            request_ids.append(identity)
            assert state["status"] == "PROCESSING"
            assert await publish_once(queue)
            assert not await publish_once(queue)
            assert len(queue.messages) == 1
            with psycopg.connect(url) as conn:
                assert conn.execute("SELECT count(*) FROM chat.chat_outbox").fetchone()[0] == 0
            expire_request(url, identity)
            await maintain_sqs()
        else:
            assert state["status"] == "FAILED"
        return state

    monkeypatch.setattr(chat_routes, "request_state", advance_after_accept)
    response = client.post(
        "/api/chat/v1/conversations/chat-requests",
        headers={**headers, "Idempotency-Key": str(uuid4())},
        json={"conversationId": None, "text": "추천해 줘"},
    )
    assert response.status_code == 200
    (identity,) = request_ids
    data = client.get(f"/api/chat/v1/chat-requests/{identity}", headers=headers).json()["data"]
    state = data["chatRequest"]
    error_frame = response.text.split("event: error\ndata: ", 1)[1].splitlines()[0]
    assert json.loads(error_frame) == {"chatRequestId": identity, **state["error"], "quotaCharged": True}
    assert state["status"] == "FAILED"
    assert state["error"]["code"] == "AI_TIMEOUT"
    assert state["quotaCharged"] is True
    assert "event: done" not in response.text
    assert not calls
    assert not queue.deleted
    assert client.get("/api/chat/v1/message-quota", headers=headers).json()["data"]["chatQuota"]["used"] == 1


def test_worker_exit_after_claim_does_not_recall_or_recharge(flow, monkeypatch):  # noqa: F811
    client, headers, identity = enqueue(flow, monkeypatch)
    queue = TestQueue()
    assert asyncio.run(publish_once(queue))
    job = asyncio.run(claim(identity))
    assert job is not None
    asyncio.run(receive_once(app, queue))
    assert queue.deleted == ["receipt"]
    with psycopg.connect(flow[3]) as conn:
        assert conn.execute("SELECT status, lease_owner FROM chat.chat_requests").fetchone() == (
            "PROCESSING",
            job["owner"],
        )
    assert not flow[-1]
    expire_request(flow[3], identity)
    asyncio.run(maintain_sqs())
    state = client.get(f"/api/chat/v1/chat-requests/{identity}", headers=headers).json()["data"][
        "chatRequest"
    ]
    assert state["status"] == "FAILED"
    assert state["error"]["code"] == "AI_TIMEOUT"
    assert not flow[-1]
    assert client.get("/api/chat/v1/message-quota", headers=headers).json()["data"]["chatQuota"]["used"] == 1


def test_publish_repeats_after_outbox_delete_rollback(flow, monkeypatch):  # noqa: F811
    client, headers, identity = enqueue(flow, monkeypatch)
    queue = TestQueue()
    with psycopg.connect(flow[3]) as conn:
        conn.execute("""
            CREATE FUNCTION chat.reject_outbox_delete() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN RAISE EXCEPTION 'outbox delete failed'; END;
            $$;
            CREATE TRIGGER reject_outbox_delete BEFORE DELETE ON chat.chat_outbox
            FOR EACH ROW EXECUTE FUNCTION chat.reject_outbox_delete()
        """)
    try:
        with pytest.raises(DBAPIError, match="outbox delete failed"):
            asyncio.run(publish_once(queue))
        assert len(queue.messages) == 1
        with psycopg.connect(flow[3]) as conn:
            assert conn.execute("SELECT chat_request_id FROM chat.chat_outbox").fetchone()[0] == UUID(
                identity
            )
    finally:
        with psycopg.connect(flow[3]) as conn:
            conn.execute("DROP TRIGGER reject_outbox_delete ON chat.chat_outbox")
            conn.execute("DROP FUNCTION chat.reject_outbox_delete()")

    assert asyncio.run(publish_once(queue))
    assert len(queue.messages) == 2
    assert [json.loads(message["Body"])["chatRequestId"] for message in queue.messages] == [
        identity,
        identity,
    ]
    asyncio.run(receive_once(app, queue))
    asyncio.run(receive_once(app, queue))
    state = client.get(f"/api/chat/v1/chat-requests/{identity}", headers=headers).json()["data"][
        "chatRequest"
    ]
    assert state["status"] == "COMPLETED"
    assert len(flow[-1]) == 1
    assert queue.deleted == ["receipt", "receipt"]
    assert client.get("/api/chat/v1/message-quota", headers=headers).json()["data"]["chatQuota"]["used"] == 1
