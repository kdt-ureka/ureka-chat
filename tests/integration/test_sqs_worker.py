import asyncio
import json
from datetime import UTC, datetime
from uuid import uuid4

import psycopg
import pytest

from app.adapters.auth import actor_from_token
from app.config import get_settings
from app.errors import DomainError
from app.main import app
from app.schemas.chat import ChatInput
from app.services.chat import accept_chat
from app.sqs import publish_once
from app.worker import maintain_sqs, receive_once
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
    persona = create_custom(flow)
    monkeypatch.setattr(get_settings(), "chat_worker_mode", "sqs")
    actor = asyncio.run(actor_from_token(headers["Authorization"]))
    key = str(uuid4())
    body = ChatInput(text="추천해 줘")
    result, replay = asyncio.run(accept_chat(actor, persona, body, key, app=app))
    assert not replay
    with pytest.raises(DomainError) as exc:
        asyncio.run(accept_chat(actor, persona, body, key, app=app))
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
    persona = create_custom(flow)
    monkeypatch.setattr(get_settings(), "chat_worker_mode", "sqs")
    with psycopg.connect(url) as conn:
        conn.execute("ALTER TABLE chat.chat_outbox ADD CONSTRAINT reject_outbox CHECK (false)")
    try:
        response = client.post(
            f"/api/chat/v1/personas/{persona}/chat-requests",
            headers={**headers, "Idempotency-Key": str(uuid4())},
            json={"text": "추천해 줘"},
        )
        assert response.status_code in {500, 503}
        with psycopg.connect(url) as conn:
            assert conn.execute("SELECT count(*) FROM chat.chat_requests").fetchone()[0] == 0
            assert conn.execute("SELECT count(*) FROM chat.chat_outbox").fetchone()[0] == 0
        quota = client.get("/api/chat/v1/message-quota", headers=headers).json()["data"]
        assert quota["chatQuota"]["used"] == 0
    finally:
        with psycopg.connect(url) as conn:
            conn.execute("ALTER TABLE chat.chat_outbox DROP CONSTRAINT reject_outbox")
