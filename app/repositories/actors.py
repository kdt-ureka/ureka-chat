from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.adapters.auth import Actor
from app.errors import DomainError


async def lock_subject(connection: AsyncConnection, actor: Actor) -> None:
    await connection.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:subject, 0))"),
        {"subject": actor.kind + ":" + actor.subject_id},
    )
    blocked = await connection.scalar(
        text("SELECT 1 FROM chat.subject_cleanup_receipts WHERE subject_kind=:kind AND subject_id=:subject"),
        {"kind": actor.kind, "subject": actor.subject_id},
    )
    if blocked:
        raise DomainError(401, "AUTH_UNAUTHORIZED", "사용할 수 없는 계정입니다")


async def ensure_actor(connection: AsyncConnection, actor: Actor) -> None:
    await lock_subject(connection, actor)
    await connection.execute(
        text(
            "INSERT INTO chat.participants(actor_id,kind,user_id,expires_at) "
            "VALUES (:actor,:kind,:user,:expiry) ON CONFLICT (actor_id) DO NOTHING"
        ),
        {"actor": actor.actor_id, "kind": actor.kind, "user": actor.user_id, "expiry": actor.expires_at},
    )
    row = (
        (
            await connection.execute(
                text(
                    "SELECT kind, user_id, status, expires_at FROM chat.participants WHERE actor_id=:actor FOR UPDATE"
                ),
                {"actor": actor.actor_id},
            )
        )
        .mappings()
        .one()
    )
    if (
        row["status"] != "ACTIVE"
        or row["kind"] != actor.kind
        or (str(row["user_id"]) if row["user_id"] else None) != actor.user_id
    ):
        raise DomainError(401, "AUTH_UNAUTHORIZED", "사용할 수 없는 계정입니다")
    # Preserve the first guest expiry. A later token must not extend its lifetime.
    if row["expires_at"] is not None:
        from datetime import datetime, timezone

        if row["expires_at"] <= datetime.now(timezone.utc):
            raise DomainError(401, "AUTH_UNAUTHORIZED", "비회원 이용 기간이 끝났습니다")
