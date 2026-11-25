from copy import deepcopy

from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncConnection

from app.adapters.auth import Actor
from app.errors import invalid
from app.repositories.preferences import active_ott_ids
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
    refs, excluded = [], []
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
    history = (
        (
            await conn.execute(
                text(
                    "WITH history AS ("
                    "SELECT m.payload->'executionVersions' AS versions, r.completed_at, "
                    "r.chat_request_id AS identity FROM chat.chat_requests r JOIN chat.messages m "
                    "ON m.message_id=r.assistant_message_id "
                    "WHERE r.actor_id=:actor AND r.persona_id=:persona AND r.status='COMPLETED' "
                    "AND (CAST(:conversation AS uuid) IS NULL OR r.conversation_id=CAST(:conversation AS uuid)) "
                    "UNION ALL SELECT execution_versions,completed_at,run_id "
                    "FROM chat.recommendation_runs WHERE actor_id=:actor AND persona_id=:persona "
                    "AND status='COMPLETED' AND CAST(:conversation AS uuid) IS NULL), "
                    "latest AS (SELECT * FROM history ORDER BY completed_at DESC,identity DESC LIMIT 1), "
                    "restored AS (SELECT * FROM history WHERE versions->'interpretation' IS NOT NULL "
                    "AND versions->>'responseType' IN ('RECOMMEND','CLARIFY','CONDITION_NOTICE') "
                    "AND COALESCE(versions->>'messageCode','') NOT IN "
                    "('CONDITION_LIMIT_EXCEEDED','CONDITION_TARGET_UNSPECIFIED') "
                    "ORDER BY completed_at DESC,identity DESC LIMIT 1) "
                    "SELECT restored.versions->'interpretation' AS interpretation, "
                    "latest.versions->>'messageCode' AS latest_code, "
                    "latest.versions->>'responseType' AS latest_type, latest.identity=restored.identity AS same_row "
                    "FROM latest LEFT JOIN restored ON true"
                ),
                {"actor": actor.actor_id, "persona": persona["persona_id"], "conversation": conversation},
            )
        )
        .mappings()
        .first()
    )
    continuity: JsonObject = {}
    if history and conversation is not None and history["latest_type"] == "CONDITION_NOTICE":
        code = history["latest_code"]
        if code in {"CONDITION_LIMIT_EXCEEDED", "CONDITION_TARGET_UNSPECIFIED"}:
            if (history["interpretation"] or {}).get("intent") in {"recommend", "refine"}:
                continuity["previousChangeNotApplied"] = True
        elif history["same_row"] and code in {
            "REFERENCE_TITLE_UNSUPPORTED",
            "EXCLUDE_TITLE_UNSUPPORTED",
            "EPISODE_TARGET_UNSUPPORTED",
            "TV_RUNTIME_UNSUPPORTED",
        }:
            continuity["previousConditionNoticeCode"] = code
    saved_preferences = persona["definition"].get("preferences", {})
    preferences = {
        key: deepcopy(saved_preferences.get(key, [])) for key in ("genreIds", "ottProviderIds", "eraIds")
    }
    if actor.user_id is not None:
        preferences["ottProviderIds"] = await active_ott_ids(conn, actor)
    if "genreIds" in body:
        preferences = {**preferences, "genreIds": body["genreIds"]}
    conditions = deepcopy(body.get("conditions", {}))
    return {
        "contextMessageIds": refs,
        "screenConditions": conditions,
        "finalOverrides": deepcopy(body.get("finalOverrides", {})),
        "previousInterpretation": history["interpretation"] if history else None,
        **continuity,
        "providerInput": {
            "requestId": request_id(),
            "personaType": persona["kind"].lower(),
            "personaInstructions": persona["definition"].get("personaInstructions", ""),
            "preferences": preferences,
            "text": body.get("text", ""),
            "conditions": conditions,
            "conversationMessages": [],
            "excludedContentIds": list(dict.fromkeys(excluded)),
            "targetCount": 3,
        },
    }
