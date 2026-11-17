from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.adapters.auth import Actor


async def active_ott_ids(conn: AsyncConnection, actor: Actor) -> list[str]:
    if actor.user_id is None:
        return []
    rows = await conn.scalars(
        text(
            "SELECT ott_provider_id FROM chat.user_ott_providers WHERE user_id=:user AND is_active ORDER BY ott_provider_id"
        ),
        {"user": actor.user_id},
    )
    return [str(value) for value in rows]
