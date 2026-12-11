from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.adapters.auth import Actor, require_member
from app.adapters.providers import call_provider
from app.errors import DomainError
from app.repositories.actors import ensure_actor
from app.repositories.database import database
from app.repositories.preferences import active_ott_ids
from app.schemas.personas import OttEdit
from app.services.personas import save_otts
from app.types import JsonObject


async def preferences_data(conn: AsyncConnection, actor: Actor) -> JsonObject:
    definition = await conn.scalar(
        text("SELECT definition FROM chat.personas WHERE owner_actor_id=:actor AND kind='CUSTOM'"),
        {"actor": actor.actor_id},
    )
    saved = (definition or {}).get("preferences", {})
    return {
        "preferences": {
            "genreIds": saved.get("genreIds", []),
            "eraIds": saved.get("eraIds", []),
            "countryCodes": saved.get("countryCodes", []),
            "ottProviderIds": await active_ott_ids(conn, actor),
        }
    }


async def activity(actor: Actor) -> JsonObject:
    require_member(actor)
    async with database() as conn:
        await ensure_actor(conn, actor)
        count = await conn.scalar(
            text("SELECT count(*) FROM chat.watch_click_summaries WHERE actor_id=:actor"),
            {"actor": actor.actor_id},
        )
    return {"watchedCount": count}


async def preferences(actor: Actor) -> JsonObject:
    require_member(actor)
    async with database() as conn:
        await ensure_actor(conn, actor)
        return await preferences_data(conn, actor)


async def edit_otts(app: FastAPI, actor: Actor, body: OttEdit) -> JsonObject:
    require_member(actor)
    result = await call_provider(app, "content", "GET", "/api/content/v1/catalogs")
    try:
        valid = {item["ottProviderId"] for item in result["data"]["otts"]}
        if not set(body.ottProviderIds) <= valid:
            raise DomainError(400, "COMMON_INVALID_INPUT", "선택 항목을 확인해 주세요")
    except (KeyError, TypeError):
        raise DomainError(503, "COMMON_SERVICE_UNAVAILABLE", "선택 목록을 불러올 수 없습니다") from None
    async with database() as conn:
        await ensure_actor(conn, actor)
        await save_otts(conn, actor, body.ottProviderIds)
        return await preferences_data(conn, actor)
