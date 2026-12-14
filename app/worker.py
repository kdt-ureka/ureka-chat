"""Run independently: python -m app.worker. No HTTP request owns task execution."""

import asyncio
import json
import logging
from datetime import datetime, timezone
from socket import gaierror
from uuid import uuid4

from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.exc import DisconnectionError, OperationalError, SQLAlchemyError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from app.adapters.auth import Actor
from app.config import get_settings
from app.errors import MESSAGES, DomainError
from app.ids import new_id
from app.repositories.actors import ensure_actor
from app.repositories.database import database, database_pool
from app.services.cleanup import cleanup_subject
from app.services.idempotency import finish_key
from app.services.paid_calls import record_rejection
from app.services.results import resolve_result, save_result
from app.sqs import QUEUE_ERRORS, Queue, clean_outbox, decode, expire_requests
from app.tracing import current_chat_request_id, current_request_id
from app.types import WorkerJob


async def finish_failure(job: WorkerJob, code: str, message: str) -> None:
    message = MESSAGES.get(code, message)
    async with database() as conn:
        try:
            await ensure_actor(conn, job["actor"])
        except DomainError:
            return
        await conn.execute(
            text(
                "UPDATE chat.chat_requests SET status='FAILED',error_code=:code,error_message=:message,completed_at=CURRENT_TIMESTAMP, "
                "lease_owner=NULL,lease_until=NULL WHERE chat_request_id=:id AND status='PROCESSING' AND lease_owner=:owner"
            ),
            {"id": job["id"], "owner": job["owner"], "code": code, "message": message},
        )
        exists = await conn.scalar(
            text("SELECT 1 FROM chat.chat_requests WHERE chat_request_id=:id AND status='FAILED'"),
            {"id": job["id"]},
        )
        if exists:
            await finish_key(
                conn,
                job["snapshot"]["idempotencyId"],
                "FAILED",
                200,
                {"chatRequest": {"chatRequestId": job["id"], "status": "FAILED"}},
            )


async def claim(identity: str | None = None) -> WorkerJob | None:
    owner = str(uuid4())
    async with database() as conn:
        row = (
            (
                await conn.execute(
                    text(
                        "SELECT r.*,p.kind,p.user_id,p.expires_at FROM chat.chat_requests r JOIN chat.participants p USING(actor_id) "
                        "WHERE r.status='PROCESSING' AND (r.lease_owner IS NULL OR r.lease_until<=CURRENT_TIMESTAMP) "
                        "AND (CAST(:id AS uuid) IS NULL OR r.chat_request_id=:id) "
                        "ORDER BY r.created_at FOR UPDATE OF r SKIP LOCKED LIMIT 1"
                    ),
                    {"id": identity},
                )
            )
            .mappings()
            .first()
        )
        if not row:
            return None
        await conn.execute(
            text(
                "UPDATE chat.chat_requests SET lease_owner=:owner,lease_until=processing_deadline_at "
                "WHERE chat_request_id=:id"
            ),
            {"owner": owner, "id": row["chat_request_id"]},
        )
        return {
            "id": str(row["chat_request_id"]),
            "owner": owner,
            "actor": Actor(
                str(row["actor_id"]),
                row["kind"],
                str(row["user_id"]) if row["user_id"] else None,
                row["expires_at"],
            ),
            "persona": str(row["persona_id"]),
            "conversation": str(row["conversation_id"]),
            "snapshot": row["input_snapshot"],
            "deadline": row["processing_deadline_at"],
            "recovered": row["lease_owner"] is not None,
        }


async def run_once(app: FastAPI) -> bool:
    job = await claim()
    if not job:
        return False
    await process_job(app, job)
    return True


async def process_job(app: FastAPI, job: WorkerJob) -> None:
    remaining = (job["deadline"] - datetime.now(timezone.utc)).total_seconds()
    if remaining <= 0 or job["recovered"]:
        await finish_failure(job, "AI_TIMEOUT", "답변 생성 시간이 초과되었습니다")
        return
    trace_token = current_request_id.set(job["snapshot"]["providerInput"]["requestId"])
    chat_trace_token = current_chat_request_id.set(job["id"])
    try:
        async with asyncio.timeout(remaining):
            result, cards = await resolve_result(app, job["snapshot"], job["deadline"], job["actor"])
            async with database() as conn:
                await ensure_actor(conn, job["actor"])
                row = (
                    (
                        await conn.execute(
                            text(
                                "SELECT * FROM chat.chat_requests WHERE chat_request_id=:id AND status='PROCESSING' "
                                "AND lease_owner=:owner AND lease_until>CURRENT_TIMESTAMP FOR UPDATE"
                            ),
                            {"id": job["id"], "owner": job["owner"]},
                        )
                    )
                    .mappings()
                    .first()
                )
                if not row:
                    return True
                recommendation = await save_result(
                    conn,
                    job["actor"],
                    job["persona"],
                    job["snapshot"],
                    result,
                    cards,
                    request_id=job["id"],
                    conversation=job["conversation"],
                )
                sequence = await conn.scalar(
                    text(
                        "SELECT COALESCE(MAX(sequence_no),0)+1 FROM chat.messages WHERE conversation_id=:id"
                    ),
                    {"id": job["conversation"]},
                )
                assistant = new_id()
                await conn.execute(
                    text(
                        "INSERT INTO chat.messages(message_id,conversation_id,sequence_no,role,content,payload,status,completed_at) "
                        "VALUES (:id,:conversation,:sequence,'ASSISTANT',:content,CAST(:payload AS jsonb),'COMPLETED',CURRENT_TIMESTAMP)"
                    ),
                    {
                        "id": assistant,
                        "conversation": job["conversation"],
                        "sequence": sequence,
                        "content": result["replyText"],
                        "payload": json.dumps(
                            {
                                "recommendation": recommendation,
                                "executionVersions": result.get("executionVersions", {}),
                                "effectiveConditions": result.get("effectiveConditions", {}),
                            }
                        ),
                    },
                )
                await conn.execute(
                    text(
                        "UPDATE chat.chat_requests SET status='COMPLETED',assistant_message_id=:assistant,completed_at=CURRENT_TIMESTAMP, "
                        "lease_owner=NULL,lease_until=NULL WHERE chat_request_id=:id"
                    ),
                    {"assistant": assistant, "id": job["id"]},
                )
                await conn.execute(
                    text(
                        "UPDATE chat.conversations SET updated_at=CURRENT_TIMESTAMP WHERE conversation_id=:id"
                    ),
                    {"id": job["conversation"]},
                )
                await finish_key(
                    conn,
                    job["snapshot"]["idempotencyId"],
                    "COMPLETED",
                    200,
                    {"chatRequest": {"chatRequestId": job["id"], "status": "COMPLETED"}},
                )
    except TimeoutError:
        await finish_failure(job, "AI_TIMEOUT", "답변 생성 시간이 초과되었습니다")
    except DomainError as exc:
        await record_rejection(exc.code)
        await finish_failure(job, exc.code, exc.message)
    except Exception:
        await finish_failure(job, "INTERNAL_ERROR", "일시적인 오류가 발생했습니다")
    finally:
        current_chat_request_id.reset(chat_trace_token)
        current_request_id.reset(trace_token)


async def maintenance() -> None:
    async with database() as conn:
        guests = (
            (
                await conn.execute(
                    text(
                        "SELECT actor_id FROM chat.participants WHERE kind='GUEST' AND expires_at<=CURRENT_TIMESTAMP LIMIT 100"
                    )
                )
            )
            .scalars()
            .all()
        )
        stale = (
            (
                await conn.execute(
                    text(
                        "UPDATE chat.recommendation_runs SET status='FAILED',completed_at=CURRENT_TIMESTAMP "
                        "WHERE status='PROCESSING' AND chat_request_id IS NULL AND created_at<CURRENT_TIMESTAMP-interval '15 seconds' "
                        "RETURNING input_snapshot"
                    )
                )
            )
            .scalars()
            .all()
        )
        for snapshot in stale:
            await finish_key(conn, snapshot["idempotencyId"], "FAILED", 503, {})
        await conn.execute(
            text(
                "DELETE FROM chat.idempotency_keys WHERE expires_at<=CURRENT_TIMESTAMP AND status<>'PROCESSING'"
            )
        )
    for guest in guests:
        await cleanup_subject(new_id(), "GUEST", str(guest))


async def maintain_sqs() -> None:
    await maintenance()
    await expire_requests()
    await clean_outbox()


async def receive_once(app: FastAPI, queue: Queue) -> None:
    message = await queue.receive()
    if message is None:
        return
    try:
        identity, enqueued = decode(message["Body"])
    except (KeyError, TypeError, ValueError):
        logging.getLogger(__name__).warning("Invalid SQS chat event")
        return
    async with database() as conn:
        await conn.execute(
            text(
                "UPDATE chat.sqs_metrics SET received=received+1, redeliveries=redeliveries+:redelivered, "
                "queue_wait_seconds=queue_wait_seconds+:wait"
            ),
            {
                "redelivered": int(
                    int(message.get("Attributes", {}).get("ApproximateReceiveCount", "1")) > 1
                ),
                "wait": max(0, (datetime.now(timezone.utc) - enqueued).total_seconds()),
            },
        )
    async with database() as conn:
        stale_or_duplicate = await conn.scalar(
            text(
                "SELECT status<>'PROCESSING' OR COALESCE(lease_until>clock_timestamp(),false) "
                "FROM chat.chat_requests WHERE chat_request_id=:id"
            ),
            {"id": identity},
        )
    if stale_or_duplicate is False:
        job = await claim(identity)
        if job is None:
            # A concurrent claimant may still be committing its lease.
            return
        await process_job(app, job)
    await queue.delete(message["ReceiptHandle"])


async def run_sqs(app: FastAPI) -> None:
    queue = Queue(receiver=True)
    await queue.check()

    async def maintain() -> None:
        while True:
            try:
                await maintain_sqs()
            except (SQLAlchemyError, OSError):
                logging.getLogger(__name__).warning("SQS worker maintenance failed")
            await asyncio.sleep(get_settings().chat_worker_maintenance_interval_seconds)

    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(maintain())
        while True:
            try:
                await receive_once(app, queue)
            except (*QUEUE_ERRORS, SQLAlchemyError):
                logging.getLogger(__name__).warning("SQS chat delivery failed")
                await asyncio.sleep(0.5)


async def main() -> None:
    from app.main import app

    async with database_pool(worker=True):
        await run_worker(app)


async def run_worker(app: FastAPI) -> None:
    settings = get_settings()
    if settings.chat_worker_mode == "sqs":
        await run_sqs(app)
        return
    clock = asyncio.get_running_loop().time
    next_maintenance = clock()
    retry_delay = 1.0
    consecutive_failures = 0
    while True:
        stage = "maintenance"
        try:
            if clock() >= next_maintenance:
                await maintenance()
                next_maintenance = clock() + settings.chat_worker_maintenance_interval_seconds
            stage = "poll"
            busy = await run_once(app)
        except (OperationalError, DisconnectionError, PoolTimeoutError, gaierror) as exc:
            consecutive_failures += 1
            logging.getLogger(__name__).warning(
                "DB worker connection failed during %s (%s); consecutive_failures=%d; retrying in %g seconds",
                stage,
                type(exc).__name__,
                consecutive_failures,
                retry_delay,
            )
            await asyncio.sleep(retry_delay)
            retry_delay = min(retry_delay * 2, 5.0)
            continue
        retry_delay = 1.0
        consecutive_failures = 0
        if not busy:
            await asyncio.sleep(settings.chat_worker_poll_interval_seconds)


if __name__ == "__main__":
    asyncio.run(main())
