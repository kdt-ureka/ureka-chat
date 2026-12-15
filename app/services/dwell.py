import json
from datetime import datetime, timezone
from uuid import UUID

from fastapi import FastAPI
from pydantic import Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.adapters.auth import Actor, require_member
from app.adapters.dwell_agent import VisitSignals, request_dwell_judgment
from app.errors import DomainError
from app.ids import new_id
from app.repositories.actors import ensure_actor
from app.repositories.database import database
from app.services.paid_calls import ensure_paid_calls_allowed
from app.services.usage import KST, quota_limit
from app.types import JsonObject

DAILY_JUDGMENT_LIMIT = 5


def public_keyword(keyword: JsonObject) -> JsonObject:
    return {field: keyword[field] for field in ("type", "name", "role") if field in keyword}


async def conversation_alternatives(conn: AsyncConnection, actor: Actor, conversation: str) -> list:
    alternatives = await conn.scalar(
        text(
            "SELECT v.keyword->'alternatives' FROM chat.agent_visits v "
            "JOIN chat.chat_requests r ON r.chat_request_id=v.accepted_request_id "
            "WHERE v.actor_id=:actor AND r.actor_id=:actor AND r.conversation_id=:conversation"
        ),
        {"actor": actor.actor_id, "conversation": conversation},
    )
    return alternatives or []


class VisitJudgmentInput(VisitSignals):
    visitId: UUID = Field(strict=False)


async def judge_visit(app: FastAPI, actor: Actor, body: VisitJudgmentInput) -> tuple[JsonObject, int]:
    require_member(actor)
    keys = {"actor": actor.actor_id, "visit": str(body.visitId)}
    async with database() as conn:
        await ensure_actor(conn, actor)
        existing = (
            (
                await conn.execute(
                    text(
                        "SELECT offer_id, expires_at, keyword, processing_until, "
                        "clock_timestamp() AS now FROM chat.agent_visits WHERE actor_id=:actor AND visit_id=:visit"
                    ),
                    keys,
                )
            )
            .mappings()
            .first()
        )
        if existing:
            now = existing["now"]
            if existing["processing_until"] and existing["processing_until"] > now:
                return {"status": "PROCESSING"}, 202
            if existing["expires_at"] and existing["expires_at"] > now:
                return {
                    "action": "RECOMMEND",
                    "offerId": str(existing["offer_id"]),
                    "expiresAt": existing["expires_at"].isoformat(),
                    "keyword": public_keyword(existing["keyword"]),
                }, 200
            return {"action": "NONE"}, 200

        date = datetime.now(KST).date()
        counts = {**keys, "date": date}
        # A savepoint lets an unavailable control table fail closed while recording the visit as NONE.
        try:
            async with conn.begin_nested():
                await ensure_paid_calls_allowed(conn)
            eligible = await conn.scalar(
                text(
                    "SELECT EXISTS (SELECT 1 FROM chat.personas "
                    "WHERE owner_actor_id=:actor AND kind='CUSTOM') AND "
                    "COALESCE((SELECT used_count < daily_limit FROM chat.daily_message_usage "
                    "WHERE actor_id=:actor AND usage_date=:date AND usage_kind='CHAT'), :has_default)"
                ),
                {**counts, "has_default": quota_limit(actor, "CHAT") > 0},
            )
            reserved = await conn.scalar(
                text("SELECT count(*) FROM chat.agent_visits WHERE actor_id=:actor AND reserved_on=:date"),
                counts,
            )
            allowed = eligible and reserved < DAILY_JUDGMENT_LIMIT
        except DomainError:
            allowed = False
        await conn.execute(
            text(
                "INSERT INTO chat.agent_visits(actor_id,visit_id,reserved_on,processing_until) "
                "VALUES (:actor,:visit,:reserved_on,CASE WHEN :allowed THEN clock_timestamp()+interval '10 seconds' END)"
            ),
            {**keys, "reserved_on": date if allowed else None, "allowed": allowed},
        )
    if not allowed:
        return {"action": "NONE"}, 200

    judgment = await request_dwell_judgment(app, body)
    keyword = None
    if judgment is not None and judgment.keyword is not None:
        keyword = judgment.keyword.model_dump(exclude_none=True)
        if judgment.alternatives:
            keyword["alternatives"] = [item.model_dump(exclude_none=True) for item in judgment.alternatives]
    async with database() as conn:
        await ensure_actor(conn, actor)
        if keyword is None:
            await conn.execute(
                text(
                    "UPDATE chat.agent_visits SET processing_until=NULL WHERE actor_id=:actor AND visit_id=:visit"
                ),
                keys,
            )
            return {"action": "NONE"}, 200
        offer = new_id()
        expires = await conn.scalar(
            text(
                "UPDATE chat.agent_visits SET processing_until=NULL, offer_id=:offer, "
                "keyword=CAST(:keyword AS jsonb), expires_at=clock_timestamp()+interval '15 minutes' "
                "WHERE actor_id=:actor AND visit_id=:visit AND processing_until>clock_timestamp() "
                "RETURNING expires_at"
            ),
            {**keys, "offer": offer, "keyword": json.dumps(keyword)},
        )
    if expires is None:
        return {"action": "NONE"}, 200
    return {
        "action": "RECOMMEND",
        "offerId": offer,
        "expiresAt": expires.astimezone(timezone.utc).isoformat(),
        "keyword": public_keyword(keyword),
    }, 200
