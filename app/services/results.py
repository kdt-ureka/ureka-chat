import json
from datetime import datetime

from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.adapters.auth import Actor
from app.errors import DomainError
from app.ids import new_id
from app.services.usage import KST
from app.types import InputSnapshot, JsonObject


def bad_provider() -> DomainError:
    return DomainError(502, "AI_UPSTREAM_ERROR", "추천 결과를 불러올 수 없습니다")


async def resolve_result(
    app: FastAPI, snapshot: InputSnapshot, deadline: datetime | None = None, actor: Actor | None = None
) -> tuple[JsonObject, list[JsonObject] | None]:
    from app.services.rag_result import resolve_rag_result

    return await resolve_rag_result(app, snapshot, deadline, actor)


async def save_result(
    conn: AsyncConnection,
    actor: Actor,
    persona: str,
    snapshot: InputSnapshot,
    result: JsonObject,
    cards: list[JsonObject] | None,
    *,
    run_id: str | None = None,
    request_id: str | None = None,
    conversation: str | None = None,
) -> JsonObject | None:
    if cards is None:
        return None
    run_id = run_id or new_id()
    if request_id:
        await conn.execute(
            text(
                "INSERT INTO chat.recommendation_runs(run_id,actor_id,persona_id,conversation_id,chat_request_id,input_snapshot) "
                "VALUES (:id,:actor,:persona,:conversation,:request,CAST(:snapshot AS jsonb))"
            ),
            {
                "id": run_id,
                "actor": actor.actor_id,
                "persona": persona,
                "conversation": conversation,
                "request": request_id,
                "snapshot": json.dumps(snapshot),
            },
        )
    for rank, card in enumerate(cards, 1):
        await conn.execute(
            text(
                "INSERT INTO chat.recommendation_items(item_id,run_id,rank,content_id,display_snapshot,reason) "
                "VALUES (:id,:run,:rank,:content,CAST(:snapshot AS jsonb),:reason)"
            ),
            {
                "id": new_id(),
                "run": run_id,
                "rank": rank,
                "content": card["content"]["contentId"],
                "snapshot": json.dumps(card),
                "reason": card["reason"],
            },
        )
    created = await conn.scalar(
        text(
            "UPDATE chat.recommendation_runs SET status='COMPLETED',result_count=:count,completed_at=CURRENT_TIMESTAMP, "
            "execution_versions=CAST(:versions AS jsonb) WHERE run_id=:id AND status='PROCESSING' RETURNING created_at"
        ),
        {
            "count": len(cards),
            "id": run_id,
            "versions": json.dumps(result.get("executionVersions", {})),
        },
    )
    if created is None:
        raise bad_provider()
    return {
        "recommendationId": run_id,
        "personaId": persona,
        "items": cards,
        "shortage": len(cards) < 3,
        "aiGenerated": result["aiGenerated"],
        "createdAt": created.astimezone(KST).isoformat(),
    }
