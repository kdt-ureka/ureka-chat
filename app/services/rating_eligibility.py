import base64
import json
import re
from datetime import datetime
from uuid import UUID

from sqlalchemy import text

from app.errors import invalid
from app.repositories.database import database
from app.types import JsonObject

PAGE_SIZE = 20
MEMBER_CLICKS = """
    FROM chat.recommendation_watch_clicks AS click
    JOIN chat.participants AS participant USING (actor_id)
    WHERE click.actor_id = :actor AND participant.kind = 'MEMBER' AND participant.status = 'ACTIVE'
"""
RFC3339 = re.compile(
    r"\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[Zz]|[+-](?:[01]\d|2[0-3]):[0-5]\d)", re.ASCII
)


def _encode_cursor(actor_id: str, clicked_at: datetime, content_id: UUID) -> str:
    data = {"actorId": actor_id, "firstClickedAt": clicked_at.isoformat(), "contentId": str(content_id)}
    return base64.urlsafe_b64encode(json.dumps(data, separators=(",", ":")).encode()).decode().rstrip("=")


def _decode_cursor(cursor: str, actor_id: str) -> tuple[datetime, UUID]:
    try:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,1024}", cursor):
            raise ValueError
        raw = base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
        if base64.urlsafe_b64encode(raw).decode().rstrip("=") != cursor:
            raise ValueError
        data = json.loads(raw.decode("utf-8"))
        if (
            not isinstance(data, dict)
            or set(data) != {"actorId", "firstClickedAt", "contentId"}
            or not all(isinstance(value, str) for value in data.values())
            or str(UUID(data["actorId"])) != actor_id
            or not RFC3339.fullmatch(data["firstClickedAt"])
        ):
            raise ValueError
        timestamp = data["firstClickedAt"].upper().replace("Z", "+00:00")
        return datetime.fromisoformat(timestamp), UUID(data["contentId"])
    except (ValueError, RecursionError):
        raise invalid() from None


async def rating_eligibility(actor_id: str, content_id: str) -> bool:
    async with database() as conn:
        match = await conn.scalar(
            text("SELECT 1 " + MEMBER_CLICKS + " AND click.content_id = :content"),
            {"actor": actor_id, "content": content_id},
        )
    return match is not None


async def rating_candidates(actor_id: str, cursor: str | None) -> JsonObject:
    params = {"actor": actor_id, "limit": PAGE_SIZE + 1}
    boundary = ""
    if cursor is not None:
        clicked_at, content_id = _decode_cursor(cursor, actor_id)
        params.update(clicked=clicked_at, content=content_id)
        boundary = """
            AND (click.first_clicked_at < :clicked
                 OR (click.first_clicked_at = :clicked AND click.content_id > :content))
        """
    async with database() as conn:
        rows = (
            await conn.execute(
                text(
                    "SELECT click.content_id, click.first_clicked_at "
                    + MEMBER_CLICKS
                    + boundary
                    + " ORDER BY click.first_clicked_at DESC, click.content_id ASC LIMIT :limit"
                ),
                params,
            )
        ).all()
    page = rows[:PAGE_SIZE]
    next_cursor = None
    if len(rows) > PAGE_SIZE:
        last_content, last_click = page[-1]
        next_cursor = _encode_cursor(actor_id, last_click, last_content)
    return {
        "items": [
            {"contentId": str(content_id), "firstClickedAt": clicked_at.isoformat()}
            for content_id, clicked_at in page
        ],
        "nextCursor": next_cursor,
    }
