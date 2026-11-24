import asyncio
import logging

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection

from app.errors import DomainError
from app.repositories.database import database

logger = logging.getLogger(__name__)
REJECTION_REASONS = {
    "CHAT_DAILY_LIMIT_EXCEEDED": "personal_limit",
    "CHAT_GUEST_DAILY_LIMIT_EXCEEDED": "guest_limit",
    "CHAT_PAID_CALLS_PAUSED": "paused",
    "CHAT_PAID_CALL_STORE_UNAVAILABLE": "store_unavailable",
}


def store_unavailable() -> DomainError:
    return DomainError(
        503, "CHAT_PAID_CALL_STORE_UNAVAILABLE", "추천 상태를 확인할 수 없어요. 잠시 후 다시 시도해 주세요."
    )


async def ensure_paid_calls_allowed(conn: AsyncConnection) -> None:
    try:
        paused = await conn.scalar(text("SELECT paused FROM chat.paid_call_control WHERE singleton"))
    except (SQLAlchemyError, OSError) as exc:
        raise store_unavailable() from exc
    if paused is None:
        raise store_unavailable()
    if paused:
        raise DomainError(
            503, "CHAT_PAID_CALLS_PAUSED", "AI 기능을 일시 중단했어요. 잠시 후 다시 시도해 주세요."
        )


async def check_paid_call_start() -> None:
    try:
        async with database() as conn:
            await ensure_paid_calls_allowed(conn)
    except (SQLAlchemyError, OSError) as exc:
        raise store_unavailable() from exc


async def record_rejection(code: str) -> None:
    reason = REJECTION_REASONS.get(code)
    if reason is None:
        return
    try:
        async with asyncio.timeout(0.25), database() as conn:
            await conn.execute(
                text(
                    "INSERT INTO chat.paid_call_rejections(reason,total) VALUES (:reason,1) "
                    "ON CONFLICT (reason) DO UPDATE SET total=chat.paid_call_rejections.total+1"
                ),
                {"reason": reason},
            )
    except (SQLAlchemyError, OSError, TimeoutError):
        logger.warning("Could not record paid call rejection: %s", reason)
