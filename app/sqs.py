import asyncio
import json
import logging
import random
from datetime import UTC, datetime
from uuid import UUID

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.config import get_settings
from app.errors import MESSAGES
from app.repositories.database import database
from app.services.idempotency import finish_key

logger = logging.getLogger(__name__)
QUEUE_ERRORS = (BotoCoreError, ClientError, OSError)
BACKOFF = (0.2, 0.5, 1.0, 2.0)


class Queue:
    def __init__(self, *, receiver: bool = False) -> None:
        self.url = get_settings().chat_sqs_queue_url
        if not self.url:
            raise ValueError("CHAT_SQS_QUEUE_URL is required in SQS mode")
        self.client = boto3.client(
            "sqs",
            config=Config(
                connect_timeout=0.5,
                read_timeout=22 if receiver else 1,
                retries={"total_max_attempts": 1},
            ),
        )

    async def check(self) -> None:
        await asyncio.to_thread(
            self.client.get_queue_attributes, QueueUrl=self.url, AttributeNames=["QueueArn"]
        )

    async def send(self, request_id: str) -> None:
        body = json.dumps(
            {"eventVersion": 1, "chatRequestId": request_id, "enqueuedAt": datetime.now(UTC).isoformat()}
        )
        await asyncio.to_thread(self.client.send_message, QueueUrl=self.url, MessageBody=body)

    async def receive(self) -> dict | None:
        result = await asyncio.to_thread(
            self.client.receive_message,
            QueueUrl=self.url,
            WaitTimeSeconds=20,
            VisibilityTimeout=30,
            MessageSystemAttributeNames=["ApproximateReceiveCount"],
        )
        return next(iter(result.get("Messages", [])), None)

    async def delete(self, receipt: str) -> None:
        await asyncio.to_thread(self.client.delete_message, QueueUrl=self.url, ReceiptHandle=receipt)


def decode(body: str) -> tuple[str, datetime]:
    event = json.loads(body)
    if not isinstance(event, dict) or set(event) != {"eventVersion", "chatRequestId", "enqueuedAt"}:
        raise ValueError("Invalid event shape")
    version, identity, timestamp = event["eventVersion"], event["chatRequestId"], event["enqueuedAt"]
    if (
        type(version) is not int
        or version != 1
        or not isinstance(identity, str)
        or not isinstance(timestamp, str)
    ):
        raise ValueError("Invalid event fields")
    enqueued = datetime.fromisoformat(timestamp)
    if str(UUID(identity)) != identity or enqueued.utcoffset() != UTC.utcoffset(None) or "T" not in timestamp:
        raise ValueError("Invalid event values")
    return identity, enqueued


async def publish_once(queue: Queue) -> bool:
    async with database() as conn:
        row = (
            (
                await conn.execute(
                    text(
                        "SELECT o.chat_request_id, o.attempts, r.processing_deadline_at "
                        "FROM chat.chat_outbox o JOIN chat.chat_requests r USING (chat_request_id) "
                        "WHERE o.expired_at IS NULL AND o.attempts < 5 AND r.status='PROCESSING' "
                        "AND o.next_attempt_at <= clock_timestamp() AND r.processing_deadline_at > clock_timestamp() "
                        "ORDER BY o.next_attempt_at FOR UPDATE OF o SKIP LOCKED LIMIT 1"
                    )
                )
            )
            .mappings()
            .first()
        )
        if not row:
            return False
        identity = str(row["chat_request_id"])
        remaining = (row["processing_deadline_at"] - datetime.now(UTC)).total_seconds()
        if remaining <= 0:
            return False
        attempts = row["attempts"] + 1
        try:
            async with asyncio.timeout(remaining):
                await queue.send(identity)
        except (*QUEUE_ERRORS, TimeoutError):
            delay = BACKOFF[min(attempts - 1, len(BACKOFF) - 1)] * random.uniform(0.8, 1.2)
            await conn.execute(
                text(
                    "UPDATE chat.chat_outbox SET attempts=:attempts, "
                    "next_attempt_at=clock_timestamp() + :delay * interval '1 second' WHERE chat_request_id=:id"
                ),
                {"id": identity, "attempts": attempts, "delay": delay},
            )
            await conn.execute(text("UPDATE chat.sqs_metrics SET publish_failures=publish_failures+1"))
        else:
            await conn.execute(
                text("DELETE FROM chat.chat_outbox WHERE chat_request_id=:id"), {"id": identity}
            )
        return True


async def expire_requests(*, outbox_only: bool = False) -> None:
    async with database() as conn:
        rows = (
            await conn.execute(
                text(
                    "WITH expired AS (SELECT r.chat_request_id FROM chat.chat_requests r "
                    "WHERE r.status='PROCESSING' AND r.processing_deadline_at<=clock_timestamp() "
                    "AND (r.lease_until IS NULL OR r.lease_until<=clock_timestamp()) "
                    "AND (NOT :outbox_only OR EXISTS (SELECT 1 FROM chat.chat_outbox o "
                    "WHERE o.chat_request_id=r.chat_request_id AND o.expired_at IS NULL)) "
                    "ORDER BY r.processing_deadline_at LIMIT 100 FOR UPDATE OF r SKIP LOCKED) "
                    "UPDATE chat.chat_requests r SET status='FAILED', error_code='AI_TIMEOUT', "
                    "error_message=:message, completed_at=CURRENT_TIMESTAMP, lease_owner=NULL, lease_until=NULL "
                    "FROM expired WHERE r.chat_request_id=expired.chat_request_id "
                    "RETURNING r.chat_request_id, r.input_snapshot"
                ),
                {"outbox_only": outbox_only, "message": MESSAGES["AI_TIMEOUT"]},
            )
        ).all()
        for identity, snapshot in rows:
            await finish_key(
                conn,
                snapshot["idempotencyId"],
                "FAILED",
                200,
                {"chatRequest": {"chatRequestId": str(identity), "status": "FAILED"}},
            )


async def clean_outbox() -> None:
    async with database() as conn:
        await conn.execute(
            text(
                "UPDATE chat.chat_outbox SET expired_at=clock_timestamp() FROM chat.chat_requests r "
                "WHERE r.chat_request_id=chat_outbox.chat_request_id AND expired_at IS NULL "
                "AND r.status<>'PROCESSING'"
            )
        )
        await conn.execute(
            text("DELETE FROM chat.chat_outbox WHERE expired_at<=clock_timestamp()-interval '1 hour'")
        )


async def publish_forever(queue: Queue) -> None:
    next_cleanup = 0.0
    clock = asyncio.get_running_loop().time
    while True:
        try:
            if clock() >= next_cleanup:
                await expire_requests(outbox_only=True)
                await clean_outbox()
                next_cleanup = clock() + 1
            if await publish_once(queue):
                continue
        except (SQLAlchemyError, OSError):
            logger.warning("SQS outbox transaction failed")
        except Exception as exc:
            logger.error("Unexpected SQS outbox publisher failure (%s)", type(exc).__name__)
        await asyncio.sleep(0.1)
