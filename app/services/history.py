import base64
import json
from datetime import datetime
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import RowMapping

from app.adapters.auth import Actor
from app.errors import DomainError, not_found
from app.repositories.actors import ensure_actor
from app.repositories.database import database
from app.services.personas import owned_persona
from app.services.stored_results import stored_recommendation
from app.types import JsonObject


def encode_cursor(sequence: int) -> str:
    return base64.urlsafe_b64encode(json.dumps(sequence).encode()).decode()


def decode_cursor(cursor: str | None) -> int | None:
    if cursor is None:
        return None
    try:
        value = json.loads(base64.b64decode(cursor, altchars=b"-_", validate=True))
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            raise ValueError()
        return value
    except (ValueError, TypeError):
        raise DomainError(400, "COMMON_INVALID_CURSOR", "목록 위치를 확인해 주세요") from None


def conversation_json(row: RowMapping) -> JsonObject:
    return {
        "conversationId": str(row["conversation_id"]),
        "personaId": str(row["persona_id"]),
        "personaType": row["kind"],
        "lastMessageAt": row["last_message_at"],
        "updatedAt": row["updated_at"],
    }


BASE = (
    "SELECT c.*,p.kind,(SELECT max(created_at) FROM chat.messages m WHERE m.conversation_id=c.conversation_id) AS last_message_at "
    "FROM chat.conversations c JOIN chat.personas p USING(persona_id) "
)


async def persona_conversation(actor: Actor, persona: str) -> JsonObject:
    async with database() as conn:
        await ensure_actor(conn, actor)
        await owned_persona(conn, actor, persona)
        row = (
            (
                await conn.execute(
                    text(BASE + "WHERE c.actor_id=:actor AND c.persona_id=:persona"),
                    {"actor": actor.actor_id, "persona": persona},
                )
            )
            .mappings()
            .first()
        )
    return {"conversation": conversation_json(row) if row else None}


async def conversations(actor: Actor, limit: int, cursor: str | None) -> JsonObject:
    after, timestamp = None, None
    if cursor:
        try:
            pair = json.loads(base64.b64decode(cursor, altchars=b"-_", validate=True))
            if not isinstance(pair, list) or len(pair) != 2:
                raise ValueError()
            timestamp, after = datetime.fromisoformat(pair[0]), str(UUID(pair[1]))
            if timestamp.tzinfo is None:
                raise ValueError()
        except (ValueError, TypeError, UnicodeError):
            raise DomainError(400, "COMMON_INVALID_CURSOR", "목록 위치를 확인해 주세요") from None
    async with database() as conn:
        await ensure_actor(conn, actor)
        if after and not await conn.scalar(
            text("SELECT 1 FROM chat.conversations WHERE conversation_id=:id AND actor_id=:actor"),
            {"id": after, "actor": actor.actor_id},
        ):
            raise DomainError(400, "COMMON_INVALID_CURSOR", "목록 위치를 확인해 주세요")
        rows = (
            (
                await conn.execute(
                    text(
                        BASE + "WHERE c.actor_id=:actor AND (CAST(:after AS uuid) IS NULL OR "
                        "(c.updated_at,c.conversation_id)<(CAST(:stamp AS timestamptz),CAST(:after AS uuid))) "
                        "ORDER BY c.updated_at DESC,c.conversation_id DESC LIMIT :limit"
                    ),
                    {"actor": actor.actor_id, "after": after, "stamp": timestamp, "limit": limit + 1},
                )
            )
            .mappings()
            .all()
        )
    next_cursor = None
    if len(rows) > limit:
        last = rows[limit - 1]
        next_cursor = base64.urlsafe_b64encode(
            json.dumps([last["updated_at"].isoformat(), str(last["conversation_id"])]).encode()
        ).decode()
    return {"items": [conversation_json(r) for r in rows[:limit]], "nextCursor": next_cursor}


async def messages(actor: Actor, conversation: str | None, limit: int, cursor: str | None) -> JsonObject:
    after = decode_cursor(cursor)
    async with database() as conn:
        await ensure_actor(conn, actor)
        if not await conn.scalar(
            text("SELECT 1 FROM chat.conversations WHERE conversation_id=:id AND actor_id=:actor"),
            {"id": conversation, "actor": actor.actor_id},
        ):
            raise not_found()
        rows = (
            (
                await conn.execute(
                    text(
                        "SELECT * FROM chat.messages WHERE conversation_id=:id AND (CAST(:after AS bigint) IS NULL OR sequence_no<:after) "
                        "ORDER BY sequence_no DESC LIMIT :limit"
                    ),
                    {"id": conversation, "after": after, "limit": limit + 1},
                )
            )
            .mappings()
            .all()
        )
    return {
        "items": [
            {
                "messageId": str(r["message_id"]),
                "role": r["role"],
                "text": r["content"],
                "status": r["status"],
                "recommendation": stored_recommendation(r["payload"].get("recommendation")),
                "createdAt": r["created_at"],
            }
            for r in rows[:limit]
        ],
        "nextCursor": encode_cursor(rows[limit - 1]["sequence_no"]) if len(rows) > limit else None,
    }


async def delete_conversation(actor: Actor, persona: str) -> None:
    async with database() as conn:
        # Same subject/participant lock as acceptance and worker commit: serialize
        # deletion with new messages and reject an executing request atomically.
        await ensure_actor(conn, actor)
        await owned_persona(conn, actor, persona)
        conversation = await conn.scalar(
            text(
                "SELECT conversation_id FROM chat.conversations WHERE actor_id=:actor AND persona_id=:persona FOR UPDATE"
            ),
            {"actor": actor.actor_id, "persona": persona},
        )
        if conversation is not None:
            busy = await conn.scalar(
                text("SELECT 1 FROM chat.chat_requests WHERE conversation_id=:id AND status='PROCESSING'"),
                {"id": conversation},
            )
            if busy:
                raise DomainError(409, "CHAT_REQUEST_IN_PROGRESS", "답변 생성 후 다시 시도해 주세요")
            # Existing FKs cascade messages, requests, linked runs and items.
            await conn.execute(
                text("DELETE FROM chat.conversations WHERE conversation_id=:id"), {"id": conversation}
            )
        await conn.execute(
            text(
                "DELETE FROM chat.idempotency_keys WHERE actor_id=:actor AND scope_persona_id=:persona "
                "AND endpoint_key='POST /personas/{personaId}/chat-requests'"
            ),
            {"actor": actor.actor_id, "persona": persona},
        )
