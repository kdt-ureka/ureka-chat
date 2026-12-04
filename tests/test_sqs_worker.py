import asyncio
from unittest.mock import AsyncMock

import pytest

from app import sqs
from app.config import Settings


def test_worker_defaults_to_database():
    assert Settings(_env_file=None).chat_worker_mode == "db"


def test_publisher_logs_unexpected_failure_and_keeps_running(monkeypatch, caplog):
    publisher = AsyncMock(side_effect=[RuntimeError("private details"), asyncio.CancelledError()])
    monkeypatch.setattr(sqs, "expire_requests", AsyncMock())
    monkeypatch.setattr(sqs, "clean_outbox", AsyncMock())
    monkeypatch.setattr(sqs, "publish_once", publisher)
    queue = object()

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(sqs.publish_forever(queue))

    assert publisher.await_count == 2
    assert "Unexpected SQS outbox publisher failure (RuntimeError)" in caplog.text
    assert "private details" not in caplog.text
