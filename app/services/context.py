from copy import deepcopy

from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncConnection

from app.adapters.auth import Actor
from app.errors import invalid
from app.tracing import request_id
from app.types import InputSnapshot, JsonObject


async def snapshot(
    conn: AsyncConnection,
    actor: Actor,
    persona: RowMapping,
    *,
    body: JsonObject,
    conversation: str | None = None,
    previous: str | None = None,
) -> InputSnapshot:
    messages, refs, excluded = [], [], []
    if conversation:
        rows = (
            (
                await conn.execute(
                    text(
                        "SELECT message_id,role,content FROM chat.messages WHERE conversation_id=:conversation "
                        "AND status='COMPLETED' ORDER BY sequence_no DESC LIMIT 20"
                    ),
                    {"conversation": conversation},
                )
            )
            .mappings()
            .all()
        )
        for row in reversed(rows):
            messages.append({"role": row["role"], "text": row["content"]})
            refs.append(str(row["message_id"]))
    # Explicit references must belong to this actor/persona. Empty/failed results
    # do not replace the last nonempty successful recommendation.
    if previous:
        valid = await conn.scalar(
            text(
                "SELECT 1 FROM chat.recommendation_runs WHERE run_id=:previous AND actor_id=:actor AND persona_id=:persona"
            ),
            {"previous": previous, "actor": actor.actor_id, "persona": persona["persona_id"]},
        )
        if not valid:
            raise invalid("이전 추천을 확인해 주세요")
    previous_valid = await conn.scalar(
        text(
            "SELECT run_id FROM chat.recommendation_runs WHERE actor_id=:actor AND persona_id=:persona "
            "AND status='COMPLETED' AND result_count>0 ORDER BY completed_at DESC,run_id DESC LIMIT 1"
        ),
        {"actor": actor.actor_id, "persona": persona["persona_id"]},
    )
    if previous_valid:
        excluded = [
            str(x)
            for x in (
                await conn.execute(
                    text(
                        "SELECT content_id FROM chat.recommendation_items WHERE run_id=:previous ORDER BY rank"
                    ),
                    {"previous": previous_valid},
                )
            ).scalars()
        ]
    last_input = await conn.scalar(
        text(
            "SELECT input_snapshot FROM ("
            "SELECT r.input_snapshot || jsonb_build_object('effectiveConditions',m.payload->'effectiveConditions') AS input_snapshot,r.completed_at,r.chat_request_id AS identity FROM chat.chat_requests r LEFT JOIN chat.messages m ON m.message_id=r.assistant_message_id "
            "WHERE r.actor_id=:actor AND r.persona_id=:persona AND r.status='COMPLETED' UNION ALL "
            "SELECT input_snapshot || jsonb_build_object('effectiveConditions',execution_versions->'effectiveConditions'),completed_at,run_id AS identity FROM chat.recommendation_runs "
            "WHERE actor_id=:actor AND persona_id=:persona AND status='COMPLETED') q "
            "ORDER BY completed_at DESC,identity DESC LIMIT 1"
        ),
        {"actor": actor.actor_id, "persona": persona["persona_id"]},
    )
    prior_conditions = (last_input or {}).get("effectiveConditions") or (last_input or {}).get(
        "providerInput", {}
    ).get("conditions", {})
    preferences = deepcopy(persona["definition"].get("preferences", {}))
    if "genreIds" in body:
        preferences = {**preferences, "genreIds": body["genreIds"]}
    conditions = {**prior_conditions, **body.get("conditions", {}), **body.get("finalOverrides", {})}
    minimum, maximum = conditions.get("minRuntimeMinutes"), conditions.get("maxRuntimeMinutes")
    if minimum is not None and maximum is not None and minimum > maximum:
        raise invalid("러닝타임 범위를 확인해 주세요")
    if conditions.get("excludeWatched"):
        excluded += [
            str(x)
            for x in (
                await conn.execute(
                    text("SELECT content_id FROM chat.watch_click_summaries WHERE actor_id=:actor"),
                    {"actor": actor.actor_id},
                )
            ).scalars()
        ]
    return {
        "contextMessageIds": refs,
        "conditionOverrides": {**body.get("conditions", {}), **body.get("finalOverrides", {})},
        "providerInput": {
            "requestId": request_id(),
            "personaType": persona["kind"].lower(),
            "personaInstructions": persona["definition"].get("personaInstructions", ""),
            "preferences": preferences,
            "text": body.get("text", ""),
            "conditions": conditions,
            "conversationMessages": messages,
            "excludedContentIds": list(dict.fromkeys(excluded)),
            "targetCount": 3,
        },
    }
