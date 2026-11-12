import json
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from uuid import UUID

from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.adapters.ai import Answer, Interpretation, generate, remaining
from app.adapters.auth import Actor
from app.adapters.providers import call_provider, validate_conditions
from app.errors import DomainError
from app.ids import new_id
from app.repositories.database import database
from app.schemas.chat import ChatInput
from app.schemas.responses import Card
from app.services.usage import KST
from app.types import InputSnapshot, JsonObject


def bad_provider() -> DomainError:
    return DomainError(502, "AI_UPSTREAM_ERROR", "추천 결과를 불러올 수 없습니다")


async def resolve_result(
    app: FastAPI, snapshot: InputSnapshot, deadline: datetime | None = None, actor: Actor | None = None
) -> tuple[JsonObject, list[JsonObject] | None]:
    deadline = deadline or datetime.now(timezone.utc) + timedelta(seconds=15)
    context = deepcopy(snapshot["providerInput"])
    stages = {}
    mode = "RAG"
    query = context["text"]
    if snapshot.get("requestKind") != "GENRE":
        catalogs = await call_provider(
            app, "content", "GET", "/api/content/v1/catalogs", timeout=remaining(deadline)
        )
        if not isinstance(catalogs.get("data"), dict):
            raise DomainError(503, "COMMON_SERVICE_UNAVAILABLE", "")
        interpretation_input = {**context, "catalogs": catalogs["data"]}
        interpretation = await generate(app, "interpret", interpretation_input, Interpretation, deadline)
        stages["interpret"] = interpretation.pop("execution")
        mode, query = interpretation["intent"], interpretation["query"]
        extracted = interpretation.get("conditions", {})
        stages["interpretation"] = {"intent": mode, "query": query, "conditions": extracted}
        context["conditions"] = {
            **context["conditions"],
            **extracted,
            **snapshot.get("conditionOverrides", {}),
        }
        try:
            await validate_conditions(app, ChatInput(text=context["text"], conditions=context["conditions"]))
        except DomainError as exc:
            if exc.status == 400:
                raise bad_provider() from None
            raise
        except ValueError:
            raise bad_provider() from None
    if context["conditions"].get("excludeWatched") and actor is not None:
        async with database() as conn:
            watched = (
                await conn.execute(
                    text("SELECT content_id FROM chat.watch_click_summaries WHERE actor_id=:actor"),
                    {"actor": actor.actor_id},
                )
            ).scalars()
            context["excludedContentIds"] = list(
                dict.fromkeys([*context["excludedContentIds"], *(str(x) for x in watched)])
            )
    if mode == "RAG" and not query.strip():
        if snapshot.get("requestKind") == "GENRE":
            query = "사용자가 선택한 장르와 취향에 맞는 작품 추천"
        else:
            raise bad_provider()
    picks, cards = None, None
    if mode == "RAG":
        search_input = {
            "contractVersion": "recommend-search-v2",
            "requestId": context["requestId"],
            "deadlineAt": deadline.astimezone(KST).isoformat(),
            "query": query,
            "preferences": context["preferences"],
            "conditions": context["conditions"],
            "excludedContentIds": context["excludedContentIds"],
            "targetCount": 3,
        }
        search = await call_provider(
            app,
            "recommend",
            "POST",
            "/internal/v1/recommendations",
            body=search_input,
            timeout=remaining(deadline),
        )
        if search.get("contractVersion") != "recommend-search-v2" or not isinstance(
            search.get("metadata"), dict
        ):
            raise bad_provider()
        picks = search.get("candidates")
        if not isinstance(picks, list) or len(picks) > 3:
            raise bad_provider()
        ids = []
        for pick in picks:
            try:
                identity = str(UUID(pick["contentId"]))
                if identity != pick["contentId"] or identity in ids or not isinstance(pick["evidence"], list):
                    raise ValueError()
                if not all(isinstance(x, str) for x in pick["evidence"]):
                    raise ValueError()
                ids.append(identity)
            except (KeyError, TypeError, ValueError):
                raise bad_provider() from None
        if search["metadata"].get("resultCount") != len(picks):
            raise bad_provider()
        stages["search"] = search["metadata"]
        cards = []
        if ids:
            data = await call_provider(
                app,
                "content",
                "GET",
                "/internal/v1/contents",
                params=[("contentIds", identity) for identity in ids],
                timeout=remaining(deadline),
            )
            try:
                details = {item["content"]["contentId"]: item for item in data["items"]}
                for pick in picks:
                    identity = pick["contentId"]
                    if identity in details and identity not in context["excludedContentIds"]:
                        detail = details[identity]
                        if (
                            not isinstance(detail["content"].get("title"), str)
                            or not detail["content"]["title"].strip()
                        ):
                            raise ValueError()
                        cards.append(
                            Card.model_validate(
                                {
                                    "content": detail["content"],
                                    "externalRating": detail.get("externalRating"),
                                    "watchProviders": detail.get("watchProviders", []),
                                    "reason": "pending",
                                }
                            ).model_dump(mode="json")
                        )
            except (KeyError, TypeError, ValueError):
                raise bad_provider() from None
    answer_input = {
        **context,
        "mode": mode,
        "cards": cards,
        "evidence": picks,
        "verifiedContentIds": [card["content"]["contentId"] for card in cards] if cards is not None else None,
        "recommendationCount": len(cards) if cards is not None else 0,
    }
    answer = await generate(app, "answer", answer_input, Answer, deadline)
    stages["answer"] = answer.pop("execution")
    if not answer["replyText"].strip():
        raise bad_provider()
    reasons = answer["recommendations"]
    if cards is None:
        if reasons is not None:
            raise bad_provider()
    else:
        if not isinstance(reasons, list):
            raise bad_provider()
        expected = [card["content"]["contentId"] for card in cards]
        if len(reasons) != len(expected) or {x["contentId"] for x in reasons} != set(expected):
            raise bad_provider()
        by_id = {pick["contentId"]: pick["reason"] for pick in reasons}
        for card in cards:
            if not by_id[card["content"]["contentId"]].strip():
                raise bad_provider()
            card["reason"] = by_id[card["content"]["contentId"]]
    remaining(deadline)
    stages["effectiveConditions"] = context["conditions"]
    answer["executionVersions"] = stages
    answer["effectiveConditions"] = context["conditions"]
    return answer, cards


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
        "aiGenerated": True,
        "createdAt": created.astimezone(KST).isoformat(),
    }
