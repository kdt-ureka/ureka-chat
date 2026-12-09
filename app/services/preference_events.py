import asyncio
import logging
from datetime import datetime, timezone
from uuid import uuid4

from fastapi import FastAPI
from sqlalchemy import text

from app.adapters.auth import Actor, require_member
from app.adapters.providers import call_provider
from app.config import get_settings
from app.errors import DomainError
from app.repositories.actors import ensure_actor
from app.repositories.database import database
from app.types import JsonObject


async def notify_preference_event(
    app: FastAPI,
    actor: Actor,
    content: str,
    event_id: str,
    occurred_at: datetime,
    *,
    action: str,
    screen: str,
) -> None:
    if actor.kind != "MEMBER" or actor.user_id is None or not get_settings().chat_preference_events_enabled:
        return
    try:
        async with asyncio.timeout(0.5):
            await call_provider(
                app,
                "content",
                "POST",
                f"/internal/v1/users/{actor.user_id}/preference-events",
                body={
                    "eventId": event_id,
                    "contentId": content,
                    "action": action,
                    "screen": screen,
                    "occurredAt": occurred_at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
                },
                timeout=0.5,
                allow_no_content=True,
            )
    except (DomainError, TimeoutError, RecursionError):
        logging.getLogger(__name__).warning("Preference event delivery failed: action=%s", action)


async def ignore_content(app: FastAPI, actor: Actor, content: str) -> JsonObject:
    require_member(actor)
    async with database() as conn:
        await ensure_actor(conn, actor)
        occurred_at = await conn.scalar(
            text(
                "INSERT INTO chat.ignored_contents(actor_id,user_id,content_id,created_at,expires_at) "
                "SELECT :actor,:user,:content,recorded_at,recorded_at + interval '3 months' "
                "FROM (SELECT clock_timestamp() AS recorded_at) AS occurrence "
                "ON CONFLICT (user_id,content_id) DO UPDATE SET "
                "actor_id=EXCLUDED.actor_id,created_at=EXCLUDED.created_at,expires_at=EXCLUDED.expires_at "
                "RETURNING created_at"
            ),
            {"actor": actor.actor_id, "user": actor.user_id, "content": content},
        )
    await notify_preference_event(
        app, actor, content, str(uuid4()), occurred_at, action="NOT_INTERESTED", screen="RECOMMENDATION"
    )
    return {"contentId": content, "ignored": True}
