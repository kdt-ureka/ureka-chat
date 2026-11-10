from sqlalchemy import text

from app.adapters.auth import Actor
from app.errors import DomainError
from app.repositories.database import database


async def cleanup_subject(request_id: str, kind: str, subject: str) -> None:
    actor = Actor(subject, kind, subject if kind == "MEMBER" else None, None)
    async with database() as conn:
        await conn.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:subject,0))"),
            {"subject": kind + ":" + subject},
        )
        previous = (
            (
                await conn.execute(
                    text(
                        "SELECT subject_kind, subject_id, status FROM chat.subject_cleanup_receipts WHERE cleanup_request_id=:id"
                    ),
                    {"id": request_id},
                )
            )
            .mappings()
            .first()
        )
        if previous and (previous["subject_kind"] != kind or str(previous["subject_id"]) != subject):
            raise DomainError(409, "COMMON_IDEMPOTENCY_CONFLICT", "요청 내용이 다릅니다")
        if previous and previous["status"] == "COMPLETED":
            return
        await conn.execute(
            text(
                "INSERT INTO chat.subject_cleanup_receipts(subject_id,subject_kind,cleanup_request_id) "
                "VALUES (:subject,:kind,:id) ON CONFLICT (subject_kind,subject_id) DO NOTHING"
            ),
            {"subject": actor.subject_id, "kind": kind, "id": request_id},
        )
        column = "user_id" if kind == "MEMBER" else "actor_id"
        await conn.execute(
            text(f"DELETE FROM chat.participants WHERE {column}=:subject"), {"subject": subject}
        )
        await conn.execute(
            text(
                "UPDATE chat.subject_cleanup_receipts SET status='COMPLETED',completed_at=CURRENT_TIMESTAMP "
                "WHERE subject_kind=:kind AND subject_id=:subject"
            ),
            {"kind": kind, "subject": subject},
        )
