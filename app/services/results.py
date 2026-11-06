import json
from uuid import UUID

from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.adapters.auth import Actor
from app.adapters.providers import call_provider
from app.errors import DomainError
from app.ids import new_id
from app.schemas.responses import Card
from app.services.usage import KST
from app.types import InputSnapshot, JsonObject


def bad_provider() -> DomainError:
    return DomainError(502, "AI_UPSTREAM_ERROR", "추천 결과를 불러올 수 없습니다")


async def resolve_result(app: FastAPI, snapshot: InputSnapshot) -> tuple[JsonObject, list[JsonObject] | None]:
    result = await call_provider(
        app, "recommend", "POST", "/internal/v1/recommendations", body=snapshot["providerInput"]
    )
    if (
        "recommendations" not in result
        or not isinstance(result.get("replyText"), str)
        or not result["replyText"].strip()
    ):
        raise bad_provider()
    picks = result["recommendations"]
    if picks is None:
        return result, None
    if not isinstance(picks, list) or len(picks) > 3:
        raise bad_provider()
    ids = []
    for item in picks:
        try:
            identity = str(UUID(item["contentId"]))
            if identity in ids or not isinstance(item["reason"], str) or not item["reason"].strip():
                raise ValueError()
            ids.append(identity)
        except (KeyError, ValueError, TypeError):
            raise bad_provider() from None
    cards = []
    if ids:
        data = await call_provider(
            app,
            "content",
            "GET",
            "/internal/v1/contents",
            params=[("contentIds", identity) for identity in ids],
        )
        try:
            details = {item["content"]["contentId"]: item for item in data["items"]}
            for item in picks:
                if (
                    item["contentId"] in details
                    and item["contentId"] not in snapshot["providerInput"]["excludedContentIds"]
                ):
                    detail = details[item["contentId"]]
                    content = detail["content"]
                    if not isinstance(content.get("title"), str) or not content["title"].strip():
                        raise ValueError()
                    cards.append(
                        Card.model_validate(
                            {
                                "content": content,
                                "externalRating": detail.get("externalRating"),
                                "watchProviders": detail.get("watchProviders", []),
                                "reason": item["reason"],
                            }
                        ).model_dump(mode="json")
                    )
        except (KeyError, TypeError, ValueError):
            raise bad_provider() from None
    return result, cards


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
            "versions": json.dumps({k: result.get(k) for k in ("promptVersion", "modelVersion")}),
        },
    )
    if created is None:
        raise bad_provider()
    return {
        "recommendationId": run_id,
        "personaId": persona,
        "items": cards,
        "shortage": len(cards) < 3,
        "aiGenerated": True,
        "createdAt": created.astimezone(KST).isoformat(),
    }
