"""RAG consumer: one recommend call, no chat interpretation or answer model."""

import asyncio
from copy import deepcopy
from datetime import datetime, timedelta, timezone

from fastapi import FastAPI
from pydantic import ValidationError
from sqlalchemy import text

from app.adapters.ai import remaining
from app.adapters.auth import Actor
from app.adapters.providers import call_provider
from app.config import get_settings
from app.errors import DomainError
from app.repositories.database import database
from app.schemas.rag import RagInterpretation, RagResponse
from app.schemas.responses import Card
from app.services.usage import KST
from app.types import InputSnapshot, JsonObject

M1 = "조건에 맞는 작품을 찾지 못했어요."
M3 = "콘텐츠 추천을 찾아 드리는 일만 할 수 있어요. 어떤 기분이나 상황인지 알려주세요."
TITLE_UNAVAILABLE = "제목으로 작품을 찾는 기능은 아직 준비 중이에요. 원하는 분위기나 조건을 알려주세요."


def bad_response() -> DomainError:
    return DomainError(502, "AI_UPSTREAM_ERROR", "")


async def resolve_rag_result(
    app: FastAPI, snapshot: InputSnapshot, deadline: datetime | None, actor: Actor | None
) -> tuple[JsonObject, list[JsonObject] | None]:
    deadline = deadline or datetime.now(timezone.utc) + timedelta(seconds=15)
    reserve = get_settings().recommend_completion_reserve_seconds
    if reserve is None:
        raise DomainError(503, "COMMON_SERVICE_UNAVAILABLE", "추천 마감 설정을 확인해 주세요")
    recommend_deadline = deadline - timedelta(seconds=reserve)
    remaining(recommend_deadline)
    context = deepcopy(snapshot["providerInput"])
    previous = snapshot.get("previousInterpretation")
    if previous is not None:
        try:
            RagInterpretation.model_validate(previous)
        except (ValidationError, ValueError, RecursionError):
            raise DomainError(400, "COMMON_INVALID_INPUT", "새 추천 상담을 시작해 주세요") from None
    genre = snapshot.get("requestKind") == "GENRE"
    conditions = deepcopy(snapshot.get("screenConditions", {}))
    if genre:
        conditions["genreIds"] = context["preferences"]["genreIds"]
    body = {
        "contractVersion": "recommend-rag-v1",
        "requestId": context["requestId"],
        "deadlineAt": recommend_deadline.astimezone(KST).isoformat(),
        "requestKind": "GENRE" if genre else "CHAT",
        "query": None if genre else context["text"],
        "preferences": context["preferences"],
        "conditions": conditions,
        "finalOverrides": snapshot.get("finalOverrides", {}),
        "previousInterpretation": previous,
        "excludedContentIds": context["excludedContentIds"],
        "targetCount": 3,
    }
    try:
        async with asyncio.timeout(remaining(recommend_deadline)):
            raw = await call_provider(
                app,
                "recommend",
                "POST",
                "/internal/v1/recommendations",
                body=body,
                timeout=remaining(recommend_deadline),
            )
    except TimeoutError:
        raise DomainError(504, "AI_TIMEOUT", "") from None
    remaining(recommend_deadline)
    try:
        response = RagResponse.model_validate(raw)
    except (ValidationError, ValueError, RecursionError):
        raise bad_response() from None
    state = response.interpretation.model_dump(exclude_unset=True)
    effective = state["effectiveConditions"]
    excluded = set(context["excludedContentIds"])
    if effective.get("excludeWatched") and actor is not None:
        async with database() as conn:
            rows = (
                await conn.execute(
                    text("SELECT content_id FROM chat.watch_click_summaries WHERE actor_id=:actor"),
                    {"actor": actor.actor_id},
                )
            ).scalars()
            excluded.update(str(x) for x in rows)
    cards = None
    if response.responseType == "RECOMMEND":
        cards = []
        picks = response.recommendations or []
        ids = [pick.contentId for pick in picks]
        if ids:
            data = await call_provider(
                app,
                "content",
                "GET",
                "/internal/v1/contents",
                params=[("contentIds", x) for x in ids],
                timeout=remaining(deadline),
            )
            try:
                details = {}
                for detail in data["items"]:
                    identity = detail["content"]["contentId"]
                    if identity not in ids or identity in details:
                        raise ValueError("Unexpected detail identity")
                    if (
                        not isinstance(detail["content"].get("title"), str)
                        or not detail["content"]["title"].strip()
                    ):
                        raise ValueError("Missing title")
                    details[identity] = detail
                for pick in picks:
                    if pick.contentId not in details or pick.contentId in excluded:
                        continue
                    detail = details[pick.contentId]
                    if detail["content"].get("isAdult") is True:
                        continue
                    cards.append(
                        Card.model_validate(
                            {
                                "content": detail["content"],
                                "reason": pick.reason,
                                "externalRating": detail.get("externalRating"),
                                "watchProviders": detail.get("watchProviders", []),
                            }
                        ).model_dump(mode="json")
                    )
            except (KeyError, TypeError, ValueError):
                raise bad_response() from None
    if response.responseType == "OUT_OF_SCOPE":
        reply = TITLE_UNAVAILABLE if response.messageCode == "TITLE_SEARCH_UNAVAILABLE" else M3
    elif response.responseType == "CLARIFY":
        reply = response.notice
    else:
        reply = "조건에 맞는 작품을 골랐어요." if cards else M1
        if response.notice:
            reply += " " + response.notice
        if cards is not None and len(cards) < len(response.recommendations or []):
            reply += " 현재 조회할 수 있는 작품만 보여 드려요."
    remaining(deadline)
    versions = {
        "recommend": response.metadata.model_dump(exclude_unset=True),
        "responseType": response.responseType,
        "interpretation": state,
        "effectiveConditions": effective,
        "aiGenerated": response.aiGenerated,
    }
    return {
        "replyText": reply,
        "recommendations": None
        if cards is None
        else [{"contentId": c["content"]["contentId"], "reason": c["reason"]} for c in cards],
        "aiGenerated": response.aiGenerated,
        "effectiveConditions": effective,
        "executionVersions": versions,
    }, cards
