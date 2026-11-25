import json

from fastapi import FastAPI
from sqlalchemy import text

from app.adapters.auth import Actor, require_recommendation_member
from app.adapters.providers import effective_ott_ids, validate_conditions
from app.config import get_settings
from app.errors import DomainError, not_found
from app.ids import new_id
from app.repositories.actors import ensure_actor
from app.repositories.database import database
from app.schemas.chat import ChatInput
from app.services.context import snapshot
from app.services.idempotency import begin_key
from app.services.paid_calls import ensure_paid_calls_allowed
from app.services.personas import owned_persona
from app.services.stored_results import stored_recommendation
from app.services.usage import KST, charge
from app.types import JsonObject


async def accept_chat(
    actor: Actor, persona_id: str, body: ChatInput, key: str | None, *, app: FastAPI = None
) -> tuple[JsonObject, bool]:
    require_recommendation_member(actor)
    async with database() as conn:
        await ensure_actor(conn, actor)
        persona = await owned_persona(conn, actor, persona_id)
        if persona["kind"] != "CUSTOM":
            raise not_found()
        identity, existing = await begin_key(
            conn,
            actor,
            "POST /personas/{personaId}/chat-requests",
            f"/personas/{persona_id}/chat-requests",
            key,
            body.model_dump(exclude_unset=True),
            persona_id,
        )
        if existing:
            return existing["response_snapshot"], True
        await ensure_paid_calls_allowed(conn)
        if app is not None:
            await validate_conditions(app, body)
        conversation = await conn.scalar(
            text(
                "INSERT INTO chat.conversations(conversation_id,actor_id,persona_id) VALUES (:id,:actor,:persona) "
                "ON CONFLICT (actor_id,persona_id) DO UPDATE SET actor_id=EXCLUDED.actor_id RETURNING conversation_id"
            ),
            {"id": new_id(), "actor": actor.actor_id, "persona": persona_id},
        )
        active = await conn.scalar(
            text("SELECT 1 FROM chat.chat_requests WHERE conversation_id=:id AND status='PROCESSING'"),
            {"id": conversation},
        )
        if active:
            raise DomainError(409, "CHAT_REQUEST_IN_PROGRESS", "답변을 생성 중입니다")
        snap = await snapshot(
            conn, actor, persona, body=body.model_dump(exclude_unset=True), conversation=conversation
        )
        snap["idempotencyId"] = identity
        selected = snap["providerInput"]["preferences"].get("ottProviderIds", [])
        snap["selectedOttProviderIds"] = selected
        snap["providerInput"]["preferences"]["ottProviderIds"] = await effective_ott_ids(app, selected)
        usage_date = await charge(conn, actor, "CHAT")
        message, request = new_id(), new_id()
        sequence = await conn.scalar(
            text("SELECT COALESCE(MAX(sequence_no),0)+1 FROM chat.messages WHERE conversation_id=:id"),
            {"id": conversation},
        )
        await conn.execute(
            text(
                "INSERT INTO chat.messages(message_id,conversation_id,sequence_no,role,content,status,completed_at) "
                "VALUES (:id,:conversation,:sequence,'USER',:content,'COMPLETED',CURRENT_TIMESTAMP)"
            ),
            {"id": message, "conversation": conversation, "sequence": sequence, "content": body.text},
        )
        await conn.execute(
            text(
                "INSERT INTO chat.chat_requests(chat_request_id,actor_id,conversation_id,persona_id,user_message_id,input_snapshot,usage_date,processing_deadline_at) "
                "VALUES (:id,:actor,:conversation,:persona,:message,CAST(:snapshot AS jsonb),:date,CURRENT_TIMESTAMP+interval '15 seconds')"
            ),
            {
                "id": request,
                "actor": actor.actor_id,
                "conversation": conversation,
                "persona": persona_id,
                "message": message,
                "snapshot": json.dumps(snap),
                "date": usage_date,
            },
        )
        if get_settings().chat_worker_mode == "sqs":
            await conn.execute(
                text("INSERT INTO chat.chat_outbox(chat_request_id) VALUES (:id)"), {"id": request}
            )
    return {"chatRequestId": request, "conversationId": str(conversation), "userMessageId": message}, False


async def request_state(actor: Actor, identity: str) -> JsonObject:
    async with database() as conn:
        await ensure_actor(conn, actor)
        row = (
            (
                await conn.execute(
                    text(
                        "SELECT r.*, m.content AS assistant_text, m.payload AS assistant_payload FROM chat.chat_requests r "
                        "LEFT JOIN chat.messages m ON m.message_id=r.assistant_message_id WHERE r.chat_request_id=:id AND r.actor_id=:actor"
                    ),
                    {"id": identity, "actor": actor.actor_id},
                )
            )
            .mappings()
            .first()
        )
    if not row:
        raise not_found()
    assistant = None
    if row["assistant_message_id"]:
        assistant = {
            "messageId": str(row["assistant_message_id"]),
            "role": "ASSISTANT",
            "text": row["assistant_text"],
            "status": row["status"],
            "recommendation": stored_recommendation(row["assistant_payload"].get("recommendation")),
        }
    return {
        "chatRequestId": str(row["chat_request_id"]),
        "conversationId": str(row["conversation_id"]),
        "status": row["status"],
        "quotaCharged": True,
        "userMessageId": str(row["user_message_id"]),
        "assistantMessage": assistant,
        "error": {"code": row["error_code"], "message": row["error_message"]} if row["error_code"] else None,
        "createdAt": row["created_at"].astimezone(KST).isoformat(),
    }
