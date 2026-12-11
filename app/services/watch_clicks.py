from datetime import datetime
from urllib.parse import urlparse

from fastapi import FastAPI
from sqlalchemy import text

from app.adapters.auth import Actor
from app.adapters.providers import call_provider
from app.errors import DomainError
from app.repositories.actors import ensure_actor
from app.repositories.database import database
from app.services.idempotency import begin_key, finish_key
from app.services.preference_events import notify_preference_event
from app.types import JsonObject


async def watch_click(
    app: FastAPI,
    actor: Actor,
    content: str,
    provider: str,
    key: str | None,
    *,
    recommendation_run: str | None = None,
) -> JsonObject:
    if recommendation_run is not None and actor.kind != "MEMBER":
        raise DomainError(403, "AUTH_FORBIDDEN", "")
    payload = {"ottProviderId": provider}
    if recommendation_run is not None:
        payload["recommendationRunId"] = recommendation_run
    async with database() as conn:
        await ensure_actor(conn, actor)
        identity, existing = await begin_key(
            conn,
            actor,
            "POST /contents/{contentId}/watch-clicks",
            f"/contents/{content}/watch-clicks",
            key,
            payload,
        )
        if existing:
            return existing["response_snapshot"]
        if recommendation_run is not None:
            matches = await conn.scalar(
                text(
                    "SELECT 1 FROM chat.recommendation_runs AS run "
                    "JOIN chat.recommendation_items AS item USING (run_id) "
                    "WHERE run.run_id=:run AND run.actor_id=:actor AND run.status='COMPLETED' "
                    "AND item.content_id=:content"
                ),
                {"run": recommendation_run, "actor": actor.actor_id, "content": content},
            )
            if matches is None:
                raise DomainError(404, "CHAT_RECOMMENDATION_NOT_FOUND", "추천 결과를 찾을 수 없습니다")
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
        occurred_at: datetime = await conn.scalar(
            text(
                "INSERT INTO chat.watch_click_summaries(actor_id,content_id,last_ott_provider_id,last_clicked_at) "
                "VALUES (:actor,:content,:provider,clock_timestamp()) "
                "ON CONFLICT (actor_id,content_id) DO UPDATE SET last_clicked_at=EXCLUDED.last_clicked_at, "
                "last_ott_provider_id=EXCLUDED.last_ott_provider_id RETURNING last_clicked_at"
            ),
            {"actor": actor.actor_id, "content": content, "provider": provider},
        )
        if recommendation_run is not None:
            await conn.execute(
                text(
                    "INSERT INTO chat.recommendation_watch_clicks(actor_id, content_id) VALUES (:actor, :content) "
                    "ON CONFLICT (actor_id, content_id) DO NOTHING"
                ),
                {"actor": actor.actor_id, "content": content},
            )
        response = {"contentId": content, "ottProviderId": provider, "targetUrl": url, "watched": True}
        await finish_key(conn, identity, "COMPLETED", 201, response)
    await notify_preference_event(
        app,
        actor,
        content,
        identity,
        occurred_at,
        action="WATCH_CLICK",
        screen="RECOMMENDATION" if recommendation_run else "CONTENT_DETAIL",
    )
    return response
