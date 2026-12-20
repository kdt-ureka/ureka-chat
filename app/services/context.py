from copy import deepcopy
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncConnection

from app.adapters.auth import Actor
from app.errors import invalid
from app.repositories.preferences import active_ott_ids
from app.schemas.rag import CHANGE_NOTICE_CODES, UNSUPPORTED_NOTICE_CODES, is_search_interpretation
from app.tracing import request_id
from app.types import InputSnapshot, JsonObject

# Same limit as ignoredContentIds in the click preference contract.
IGNORED_CONTENT_LIMIT = 200
TV_DOMINANT_GENRES = frozenset({"어린이", "뉴스", "리얼리티", "토크쇼"})


async def active_ignored_content_ids(conn: AsyncConnection, user_id: str) -> list[UUID]:
    rows = await conn.execute(
        text(
            "SELECT content_id FROM chat.ignored_contents WHERE user_id=:user AND expires_at>clock_timestamp() "
            "ORDER BY created_at DESC, content_id LIMIT :limit"
        ),
        {"user": user_id, "limit": IGNORED_CONTENT_LIMIT},
    )
    return list(rows.scalars())


async def snapshot(
    conn: AsyncConnection,
    actor: Actor,
    persona: RowMapping,
    *,
    body: JsonObject,
    conversation: str | None = None,
    previous: str | None = None,
    alternative: JsonObject | None = None,
) -> InputSnapshot:
    refs = []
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
    if conversation is not None:
        items = await conn.execute(
            text(
                "SELECT i.content_id FROM chat.recommendation_runs r "
                "JOIN chat.recommendation_items i ON i.run_id=r.run_id "
                "WHERE r.actor_id=:actor AND r.persona_id=:persona AND r.conversation_id=:conversation "
                "AND r.status='COMPLETED' AND r.result_count>0 "
                "ORDER BY r.completed_at DESC, r.run_id DESC, i.rank"
            ),
            {"actor": actor.actor_id, "persona": persona["persona_id"], "conversation": conversation},
        )
    else:
        items = await conn.execute(
            text(
                "SELECT content_id FROM chat.recommendation_items WHERE run_id=("
                "SELECT run_id FROM chat.recommendation_runs WHERE actor_id=:actor AND persona_id=:persona "
                "AND status='COMPLETED' AND result_count>0 ORDER BY completed_at DESC,run_id DESC LIMIT 1"
                ") ORDER BY rank"
            ),
            {"actor": actor.actor_id, "persona": persona["persona_id"]},
        )
    shown = items.scalars().all()
    ignored = [] if actor.user_id is None else await active_ignored_content_ids(conn, actor.user_id)
    # Ignored works come first so the 1,000-item trim drops shown works before them.
    excluded = list(dict.fromkeys(str(content_id) for content_id in [*ignored, *shown]))
    history = (
        (
            await conn.execute(
                text(
                    """
                WITH completed_chat AS (
                    SELECT r.chat_request_id AS identity, r.completed_at,
                           m.payload->'executionVersions'->'interpretation' AS interpretation,
                           m.payload->'executionVersions'->>'responseType' AS response_type,
                           m.payload->'executionVersions'->>'messageCode' AS message_code
                    FROM chat.chat_requests r JOIN chat.messages m ON m.message_id=r.assistant_message_id
                    WHERE r.actor_id=:actor AND r.persona_id=:persona AND r.status='COMPLETED'
                      AND (CAST(:conversation AS uuid) IS NULL OR r.conversation_id=CAST(:conversation AS uuid))
                ), latest AS (
                    SELECT identity, response_type, message_code FROM completed_chat
                    WHERE CAST(:conversation AS uuid) IS NOT NULL
                    ORDER BY completed_at DESC, identity DESC LIMIT 1
                ), restored AS (
                    SELECT identity, interpretation, message_code FROM (
                        SELECT identity, completed_at, interpretation, message_code FROM completed_chat
                        WHERE response_type IN ('RECOMMEND','CLARIFY','CONDITION_NOTICE')
                          AND (NOT :alternative OR response_type='RECOMMEND')
                          AND message_code IS DISTINCT FROM 'CONDITION_LIMIT_EXCEEDED'
                          AND message_code IS DISTINCT FROM 'CONDITION_TARGET_UNSPECIFIED'
                        UNION ALL
                        SELECT run_id, completed_at, execution_versions->'interpretation', NULL
                        FROM chat.recommendation_runs WHERE actor_id=:actor AND persona_id=:persona
                          AND status='COMPLETED' AND execution_versions->>'responseType' IN ('RECOMMEND','CLARIFY')
                          AND CAST(:conversation AS uuid) IS NULL
                    ) candidates WHERE interpretation IS NOT NULL
                    ORDER BY completed_at DESC, identity DESC LIMIT 1
                )
                SELECT latest.identity AS latest_id, latest.response_type AS latest_type,
                       latest.message_code AS latest_code, restored.identity AS restored_id,
                       restored.interpretation, restored.message_code AS restored_code
                FROM (SELECT 1) anchor LEFT JOIN latest ON TRUE LEFT JOIN restored ON TRUE
                """
                ),
                {
                    "actor": actor.actor_id,
                    "persona": persona["persona_id"],
                    "conversation": conversation,
                    "alternative": alternative is not None,
                },
            )
        )
        .mappings()
        .one_or_none()
    )
    previous_interpretation = history["interpretation"] if history else None
    saved_preferences = persona["definition"].get("preferences", {})
    preferences = {
        key: deepcopy(saved_preferences.get(key, [])) for key in ("genreIds", "ottProviderIds", "eraIds")
    }
    if saved_preferences.get("countryCodes"):
        preferences["countryCodes"] = deepcopy(saved_preferences["countryCodes"])
    if actor.user_id is not None:
        preferences["ottProviderIds"] = await active_ott_ids(conn, actor)
    if "genreIds" in body:
        preferences = {**preferences, "genreIds": body["genreIds"]}
    conditions = deepcopy(body.get("conditions", {}))
    result: InputSnapshot = {
        "contextMessageIds": refs,
        "screenConditions": conditions,
        "finalOverrides": deepcopy(body.get("finalOverrides", {})),
        "previousInterpretation": previous_interpretation,
        "providerInput": {
            "requestId": request_id(),
            "personaType": persona["kind"].lower(),
            "personaInstructions": persona["definition"].get("personaInstructions", ""),
            "preferences": preferences,
            "text": body.get("text", ""),
            "conditions": conditions,
            "conversationMessages": [],
            "excludedContentIds": excluded,
            "targetCount": 3,
        },
    }
    if alternative is not None:
        overrides = {}
        if isinstance(previous_interpretation, dict):
            effective = previous_interpretation.get("effectiveConditions", {})
            media = previous_interpretation.get("filters", {}).get("media")
            tv_genre = alternative["type"] == "GENRE" and alternative["name"] in TV_DOMINANT_GENRES
            if media not in {"tv", "series", "variety"} and not tv_genre:
                for key in ("minRuntimeMinutes", "maxRuntimeMinutes"):
                    if effective.get(key) is not None:
                        overrides[key] = effective[key]
            if effective.get("excludeWatched") is True:
                overrides["excludeWatched"] = True
        result["previousInterpretation"] = None
        result["finalOverrides"] = overrides
    elif (
        history and history["latest_type"] == "CONDITION_NOTICE" and isinstance(previous_interpretation, dict)
    ):
        latest_id, restored_id = history["latest_id"], history["restored_id"]
        restored_code = history["restored_code"]
        if history["latest_code"] in CHANGE_NOTICE_CODES:
            if is_search_interpretation(
                previous_interpretation.get("intent"), previous_interpretation.get("semanticQuery")
            ):
                result["previousChangeNotApplied"] = True
        elif latest_id == restored_id and restored_code in UNSUPPORTED_NOTICE_CODES:
            result["previousConditionNoticeCode"] = restored_code
    return result
