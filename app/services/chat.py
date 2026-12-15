import json

from fastapi import FastAPI
from sqlalchemy import text

from app import conversation_rules
from app.adapters.auth import Actor, require_recommendation_member
from app.adapters.providers import effective_ott_ids, validate_conditions
from app.config import get_settings
from app.conversation_rules import CONVERSATION_LIMIT, conversation_title
from app.errors import DomainError, invalid, not_found
from app.ids import new_id
from app.repositories.actors import ensure_actor
from app.repositories.database import database
from app.schemas.chat import ConversationChatInput
from app.services.context import snapshot
from app.services.dwell import conversation_alternatives
from app.services.idempotency import begin_key
from app.services.paid_calls import ensure_paid_calls_allowed
from app.services.personas import owned_persona
from app.services.stored_results import stored_recommendation
from app.services.usage import KST, charge
from app.types import JsonObject


def agent_query(keyword: JsonObject) -> tuple[str, JsonObject | None]:
    name = keyword["name"]
    if keyword["type"] == "GENRE":
        return f"영화와 TV 작품을 가리지 않고 {name} 장르 작품 추천해 줘", None
    person = {field: keyword[field] for field in ("personId", "name", "role") if field in keyword}
    query = (
        f"{name} 감독의 영화 연출작을 추천해 줘"
        if person.get("role") == "DIRECTOR"
        else f"{name}의 출연작이나 연출작 추천해 줘"
    )
    return query, person if "personId" in person else None


async def accept_chat(
    actor: Actor,
    body: ConversationChatInput | None,
    key: str | None,
    *,
    app: FastAPI | None = None,
    offer_id: str | None = None,
) -> tuple[JsonObject, bool]:
    require_recommendation_member(actor)
    async with database() as conn:
        await ensure_actor(conn, actor)
        persona_id = await conn.scalar(
            text("SELECT persona_id FROM chat.personas WHERE owner_actor_id=:actor AND kind='CUSTOM'"),
            {"actor": actor.actor_id},
        )
        if persona_id is None:
            raise not_found()
        persona_id = str(persona_id)
        persona = await owned_persona(conn, actor, persona_id)
        agent_person = None
        if offer_id is not None:
            offer = (
                (
                    await conn.execute(
                        text(
                            "SELECT v.keyword, v.expires_at > clock_timestamp() AS valid, v.accepted_request_id, "
                            "r.chat_request_id, r.conversation_id, r.status FROM chat.agent_visits v "
                            "LEFT JOIN chat.chat_requests r ON r.chat_request_id=v.accepted_request_id "
                            "WHERE v.offer_id=:offer AND v.actor_id=:actor"
                        ),
                        {"offer": offer_id, "actor": actor.actor_id},
                    )
                )
                .mappings()
                .first()
            )
            if offer is None:
                raise not_found()
            if offer["accepted_request_id"] is not None:
                if offer["chat_request_id"] is None:
                    raise not_found()
                return {
                    "chatRequest": {
                        "chatRequestId": str(offer["chat_request_id"]),
                        "conversationId": str(offer["conversation_id"]),
                        "status": offer["status"],
                    }
                }, True
            if not offer["valid"]:
                raise not_found()
            query, agent_person = agent_query(offer["keyword"])
            body = ConversationChatInput(conversationId=None, text=query)
        assert body is not None
        body_json = body.model_dump(mode="json", exclude_unset=True)
        endpoint = (
            "POST /conversations/chat-requests" if offer_id is None else "POST /agent/offers/chat-requests"
        )
        path = (
            "/conversations/chat-requests" if offer_id is None else f"/agent/offers/{offer_id}/chat-requests"
        )
        identity, existing = await begin_key(
            conn,
            actor,
            endpoint,
            path,
            key,
            body_json if offer_id is None else {},
            persona_id,
            replay_processing=True,
        )
        if existing:
            if existing["status"] == "INVALIDATED":
                raise not_found()
            original = (
                (
                    await conn.execute(
                        text(
                            "SELECT chat_request_id, conversation_id, status FROM chat.chat_requests "
                            "WHERE chat_request_id=:request AND actor_id=:actor"
                        ),
                        {"request": existing["result_ref"].get("chatRequestId"), "actor": actor.actor_id},
                    )
                )
                .mappings()
                .first()
            )
            if not original:
                raise not_found()
            return {
                "chatRequest": {
                    "chatRequestId": str(original["chat_request_id"]),
                    "conversationId": str(original["conversation_id"]),
                    "status": original["status"],
                }
            }, True
        conversation = body.conversationId
        if conversation is not None and not await conn.scalar(
            text(
                "SELECT 1 FROM chat.conversations WHERE conversation_id=:id AND actor_id=:actor AND persona_id=:persona"
            ),
            {"id": conversation, "actor": actor.actor_id, "persona": persona_id},
        ):
            raise not_found()
        alternative_index = body.agentAlternativeIndex
        alternative = None
        if alternative_index is not None:
            alternatives = await conversation_alternatives(conn, actor, conversation) if conversation else []
            if alternative_index >= len(alternatives):
                raise invalid("다른 관심사 후보를 확인해 주세요")
            alternative = alternatives[alternative_index]
            query, agent_person = agent_query(alternative)
        if (
            agent_person is not None
            and (alternative_index is not None or agent_person.get("role") == "DIRECTOR")
            and not get_settings().chat_agent_person_enabled
        ):
            raise DomainError(503, "COMMON_SERVICE_UNAVAILABLE", "인물 추천을 준비 중입니다")
        await ensure_paid_calls_allowed(conn)
        if app is not None and alternative_index is None:
            await validate_conditions(app, body)
        if conversation is None:
            count = await conn.scalar(
                text("SELECT COUNT(*) FROM chat.conversations WHERE actor_id=:actor"),
                {"actor": actor.actor_id},
            )
            if count >= CONVERSATION_LIMIT:
                raise DomainError(
                    409,
                    "CHAT_CONVERSATION_LIMIT_EXCEEDED",
                    "대화는 최대 10개까지 만들 수 있습니다. 기존 대화를 삭제한 뒤 다시 시도해 주세요.",
                )
            conversation = new_id()
            title = conversation_title(body.text)
            if offer_id is not None:
                # Match the transaction timestamp used by conversations.created_at.
                created_at = (await conn.execute(text("SELECT CURRENT_TIMESTAMP"))).scalar_one()
                title = conversation_rules.agent_conversation_title(offer["keyword"]["name"], created_at)
            await conn.execute(
                text(
                    "INSERT INTO chat.conversations(conversation_id,actor_id,persona_id,title) "
                    "VALUES (:id,:actor,:persona,:title)"
                ),
                {
                    "id": conversation,
                    "actor": actor.actor_id,
                    "persona": persona_id,
                    "title": title,
                },
            )
        active = await conn.scalar(
            text("SELECT 1 FROM chat.chat_requests WHERE conversation_id=:id AND status='PROCESSING'"),
            {"id": conversation},
        )
        if active:
            raise DomainError(409, "CHAT_REQUEST_IN_PROGRESS", "답변을 생성 중입니다")
        snapshot_body = body_json if alternative_index is None else {"text": query}
        snap = await snapshot(
            conn,
            actor,
            persona,
            body=snapshot_body,
            conversation=conversation,
            alternative=alternative,
        )
        if agent_person is not None:
            snap["agentPerson"] = agent_person
        snap["idempotencyId"] = identity
        selected = snap["providerInput"]["preferences"].get("ottProviderIds", [])
        snap["selectedOttProviderIds"] = selected
        snap["providerInput"]["preferences"]["ottProviderIds"] = await effective_ott_ids(app, selected)
        usage_date = await charge(conn, actor, "CHAT")
        request = new_id()
        message = None
        if offer_id is None:
            message = new_id()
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
        await conn.execute(
            text(
                "UPDATE chat.idempotency_keys SET scope_conversation_id=:conversation, "
                "result_ref=jsonb_build_object('chatRequestId', CAST(:request AS text)) WHERE idempotency_id=:id"
            ),
            {"conversation": conversation, "request": request, "id": identity},
        )
        await conn.execute(
            text("UPDATE chat.conversations SET updated_at=CURRENT_TIMESTAMP WHERE conversation_id=:id"),
            {"id": conversation},
        )
        if offer_id is not None:
            await conn.execute(
                text("UPDATE chat.agent_visits SET accepted_request_id=:request WHERE offer_id=:offer"),
                {"request": request, "offer": offer_id},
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
        "userMessageId": str(row["user_message_id"]) if row["user_message_id"] else None,
        "assistantMessage": assistant,
        "error": {"code": row["error_code"], "message": row["error_message"]} if row["error_code"] else None,
        "createdAt": row["created_at"].astimezone(KST).isoformat(),
    }
