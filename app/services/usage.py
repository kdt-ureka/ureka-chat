from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection

from app.adapters.auth import Actor
from app.config import get_settings
from app.errors import DomainError
from app.repositories.actors import ensure_actor
from app.repositories.database import database
from app.services.paid_calls import store_unavailable
from app.types import JsonObject

KST = ZoneInfo("Asia/Seoul")


def quota_limit(actor: Actor, kind: str) -> int:
    return 3 if actor.kind == "GUEST" else (30 if kind == "CHAT" else 10)


async def charge(conn: AsyncConnection, actor: Actor, kind: str, now: datetime | None = None) -> date:
    now = now or datetime.now(KST)
    date = now.astimezone(KST).date()
    limit = quota_limit(actor, kind)
    params = {"actor": actor.actor_id, "date": date, "kind": kind, "limit": limit}
    await conn.execute(
        text(
            "INSERT INTO chat.daily_message_usage(actor_id,usage_date,usage_kind,daily_limit) VALUES (:actor,:date,:kind,:limit) "
            "ON CONFLICT DO NOTHING"
        ),
        params,
    )
    updated = await conn.scalar(
        text(
            "UPDATE chat.daily_message_usage SET used_count=used_count+1 WHERE actor_id=:actor "
            "AND usage_date=:date AND usage_kind=:kind AND used_count<daily_limit RETURNING used_count"
        ),
        params,
    )
    if updated is None:
        raise DomainError(429, "CHAT_DAILY_LIMIT_EXCEEDED", "오늘 이용 횟수를 모두 사용했습니다")
    return date


async def charge_guest_budget(conn: AsyncConnection, usage_date: date) -> None:
    try:
        updated = await conn.scalar(
            text(
                "INSERT INTO chat.guest_genre_budget (usage_date,used_count) VALUES (:date,1) "
                "ON CONFLICT (usage_date) DO UPDATE SET used_count=chat.guest_genre_budget.used_count+1 "
                "WHERE chat.guest_genre_budget.used_count < :shared_limit RETURNING used_count"
            ),
            {"date": usage_date, "shared_limit": get_settings().guest_genre_daily_limit},
        )
    except (SQLAlchemyError, OSError) as exc:
        raise store_unavailable() from exc
    if updated is None:
        raise DomainError(429, "CHAT_GUEST_DAILY_LIMIT_EXCEEDED", "오늘 비회원 추천을 모두 사용했어요.")


async def get_quota(actor: Actor) -> JsonObject:
    now = datetime.now(KST)
    date = now.date()
    resets = datetime.combine(date + timedelta(days=1), datetime.min.time(), KST).isoformat()
    async with database() as conn:
        await ensure_actor(conn, actor)
        rows = (
            (
                await conn.execute(
                    text(
                        "SELECT usage_kind, used_count, daily_limit FROM chat.daily_message_usage WHERE actor_id=:actor AND usage_date=:date"
                    ),
                    {"actor": actor.actor_id, "date": date},
                )
            )
            .mappings()
            .all()
        )
    by_kind = {r["usage_kind"]: r for r in rows}
    result = {}
    for key, kind in (("chatQuota", "CHAT"), ("genreRecommendationQuota", "GENRE_RECOMMENDATION")):
        row = by_kind.get(kind)
        used = row["used_count"] if row else 0
        limit = row["daily_limit"] if row else quota_limit(actor, kind)
        result[key] = {"limit": limit, "used": used, "remaining": max(0, limit - used), "resetsAt": resets}
    return result
