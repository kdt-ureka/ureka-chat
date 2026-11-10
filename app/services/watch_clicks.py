from urllib.parse import urlparse

from fastapi import FastAPI
from sqlalchemy import text

from app.adapters.auth import Actor
from app.adapters.providers import call_provider
from app.errors import DomainError
from app.repositories.actors import ensure_actor
from app.repositories.database import database
from app.services.idempotency import begin_key, finish_key
from app.types import JsonObject


async def watch_click(app: FastAPI, actor: Actor, content: str, provider: str, key: str | None) -> JsonObject:
    async with database() as conn:
        await ensure_actor(conn, actor)
        identity, existing = await begin_key(
            conn,
            actor,
            "POST /contents/{contentId}/watch-clicks",
            f"/contents/{content}/watch-clicks",
            key,
            {"ottProviderId": provider},
        )
        if existing:
            return existing["response_snapshot"]
        result = await call_provider(
            app, "content", "GET", f"/internal/v1/contents/{content}/watch-links/{provider}"
        )
        url = result.get("targetUrl", "")
        if (
            result.get("contentId") != content
            or result.get("ottProviderId") != provider
            or not isinstance(url, str)
            or urlparse(url).scheme != "https"
            or not urlparse(url).hostname
        ):
            raise DomainError(503, "COMMON_SERVICE_UNAVAILABLE", "시청처를 확인할 수 없습니다")
        await conn.execute(
            text(
                "INSERT INTO chat.watch_click_summaries(actor_id,content_id,last_ott_provider_id) VALUES (:actor,:content,:provider) "
                "ON CONFLICT (actor_id,content_id) DO UPDATE SET last_clicked_at=CURRENT_TIMESTAMP,last_ott_provider_id=EXCLUDED.last_ott_provider_id"
            ),
            {"actor": actor.actor_id, "content": content, "provider": provider},
        )
        response = {"contentId": content, "ottProviderId": provider, "targetUrl": url, "watched": True}
        await finish_key(conn, identity, "COMPLETED", 201, response)
        return response
