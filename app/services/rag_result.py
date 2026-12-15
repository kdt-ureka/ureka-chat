"""RAG consumer: one recommend call, no chat interpretation or answer model."""

import asyncio
from copy import deepcopy
from datetime import datetime, timedelta, timezone

from fastapi import FastAPI
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.adapters.ai import remaining
from app.adapters.auth import Actor
from app.adapters.providers import call_provider
from app.config import get_settings
from app.errors import DomainError
from app.repositories.database import database
from app.schemas.rag import (
    CHANGE_NOTICE_CODES,
    UNSUPPORTED_NOTICE_CODES,
    ClickPreference,
    RagInterpretation,
    RagResponse,
    is_search_interpretation,
)
from app.schemas.responses import Card
from app.services.paid_calls import check_paid_call_start
from app.services.usage import KST
from app.types import InputSnapshot, JsonObject

M1 = "조건에 맞는 작품을 찾지 못했어요."
M5 = "요청 조건에 가까운 작품이에요."
M3 = "콘텐츠 추천을 찾아 드리는 일만 할 수 있어요. 어떤 기분이나 상황인지 알려주세요."
PLOT_FOUND = "말씀하신 줄거리와 비슷한 작품을 찾았어요."
TITLE_UNAVAILABLE = "제목으로 작품을 찾는 기능은 아직 준비 중이에요. 원하는 분위기나 조건을 알려주세요."

CONDITION_NOTICE_TEXT = {
    "CONDITION_LIMIT_EXCEEDED": "조건이 너무 많거나 길어서 이번 요청을 적용하지 못했어요. 조건을 줄이거나 짧게 적어 다시 요청해 주세요.",
    "CONDITION_TARGET_UNSPECIFIED": "줄이거나 빼려는 조건을 구체적으로 알려 주세요.",
    "REFERENCE_TITLE_UNSUPPORTED": "지금은 특정 작품과 비슷한 작품을 찾기 어려워요. 비슷한 작품을 찾는 조건을 빼고, 원하는 장르나 분위기를 알려 주세요.",
    "EXCLUDE_TITLE_UNSUPPORTED": "지금은 작품 제목으로 제외할 수 없어요. 제목으로 제외하는 조건을 빼고 다시 요청해 주세요.",
    "EPISODE_TARGET_UNSUPPORTED": "지금은 특정 회차를 골라 추천할 수 없어요. 회차 조건을 빼고 시리즈나 예능 프로그램 단위로 다시 요청해 주세요.",
    "TV_RUNTIME_UNSUPPORTED": "TV는 러닝타임을 확인할 수 없어요. 시간 조건을 빼고 다시 요청해 주세요.",
}
TV_RUNTIME_NOTICE = "드라마·예능은 러닝타임 조건을 적용하지 못했어요."


def bad_response() -> DomainError:
    return DomainError(502, "AI_UPSTREAM_ERROR", "")


async def watched_content_ids(actor: Actor, limit: int | None = None) -> set[str]:
    async with database() as conn:
        rows = (
            await conn.execute(
                text(
                    "SELECT content_id FROM chat.watch_click_summaries WHERE actor_id=:actor ORDER BY content_id LIMIT :limit"
                ),
                {"actor": actor.actor_id, "limit": limit},
            )
        ).scalars()
        return {str(identity) for identity in rows}


async def click_preference(app: FastAPI, user_id: str, deadline: datetime) -> JsonObject | None:
    try:
        timeout = min(0.5, remaining(deadline))
        async with asyncio.timeout(timeout):
            raw = await call_provider(
                app, "content", "GET", f"/internal/v1/users/{user_id}/click-preference", timeout=timeout
            )
            summary = ClickPreference.model_validate(raw)
    except (DomainError, TimeoutError, ValidationError, RecursionError):
        return None
    if summary.clicks or summary.ignoredContentIds:
        return summary.model_dump()
    return None


async def resolve_rag_result(
    app: FastAPI, snapshot: InputSnapshot, deadline: datetime | None, actor: Actor | None
) -> tuple[JsonObject, list[JsonObject] | None]:
    deadline = deadline or datetime.now(timezone.utc) + timedelta(seconds=15)
    settings = get_settings()
    reserve = settings.recommend_completion_reserve_seconds
    if reserve is None:
        raise DomainError(503, "COMMON_SERVICE_UNAVAILABLE", "추천 마감 설정을 확인해 주세요")
    recommend_deadline = deadline - timedelta(seconds=reserve)
    remaining(recommend_deadline)
    context = deepcopy(snapshot["providerInput"])
    genre = snapshot.get("requestKind") == "GENRE"
    previous = None if genre else snapshot.get("previousInterpretation")
    if previous is not None:
        try:
            RagInterpretation.model_validate(previous)
        except (ValidationError, ValueError, RecursionError):
            raise DomainError(400, "COMMON_INVALID_INPUT", "새 추천 상담을 시작해 주세요") from None
    conditions = deepcopy(snapshot.get("screenConditions", {}))
    if genre:
        conditions["genreIds"] = context["preferences"]["genreIds"]
    recent_exclusions = dict.fromkeys(context["excludedContentIds"])
    excluded = set(recent_exclusions)
    confirmed_watched = None
    settings = get_settings()
    overrides = snapshot.get("finalOverrides", {})
    final_watch = overrides.get("excludeWatched", conditions.get("excludeWatched"))
    split_watched = settings.recommend_watched_content_ids_enabled
    lookup = (
        (final_watch is True if genre else overrides.get("excludeWatched") is not False)
        if split_watched
        else overrides.get("excludeWatched") is True
    )
    if lookup:
        if actor is None:
            raise DomainError(503, "COMMON_SERVICE_UNAVAILABLE", "시청 제외 정보를 확인할 수 없습니다")
        try:
            async with asyncio.timeout(remaining(recommend_deadline)):
                confirmed_watched = await watched_content_ids(actor, limit=1001)
        except TimeoutError:
            raise DomainError(504, "AI_TIMEOUT", "") from None
        except (SQLAlchemyError, OSError):
            raise DomainError(
                503, "COMMON_SERVICE_UNAVAILABLE", "시청 제외 정보를 확인할 수 없습니다"
            ) from None
    watched = confirmed_watched or set()
    if len(excluded | watched) > 1000:
        if genre or len(watched) > 1000:
            raise DomainError(400, "COMMON_INVALID_INPUT", "제외 작품은 최대 1000개까지 전달할 수 있습니다")
        recent_unwatched = [content_id for content_id in recent_exclusions if content_id not in watched]
        excluded = (excluded & watched) | set(recent_unwatched[: 1000 - len(watched)])
    if not split_watched:
        excluded.update(watched)
    preferences = dict(context["preferences"])
    if genre or not settings.chat_country_preferences_enabled:
        preferences.pop("countryCodes", None)
    body = {
        "contractVersion": "recommend-rag-v1",
        "requestId": context["requestId"],
        "deadlineAt": recommend_deadline.astimezone(KST).isoformat(),
        "requestKind": "GENRE" if genre else "CHAT",
        "query": None if genre else context["text"],
        "preferences": preferences,
        "conditions": conditions,
        "finalOverrides": snapshot.get("finalOverrides", {}),
        "previousInterpretation": previous,
        "excludedContentIds": sorted(excluded),
        "targetCount": 3,
    }
    person = snapshot.get("agentPerson")
    if not genre and previous is None and person is not None:
        if settings.chat_agent_person_enabled:
            body["person"] = person
        elif person.get("role") == "DIRECTOR":
            raise DomainError(503, "COMMON_SERVICE_UNAVAILABLE", "인물 추천을 준비 중입니다")
    if split_watched and confirmed_watched is not None:
        body["watchedContentIds"] = sorted(confirmed_watched)
    if settings.chat_recommend_notice_context_enabled and not genre:
        notice_code = snapshot.get("previousConditionNoticeCode")
        if previous is not None and is_search_interpretation(
            previous.get("intent"), previous.get("semanticQuery")
        ):
            if snapshot.get("previousChangeNotApplied") is True:
                body["previousChangeNotApplied"] = True
            elif notice_code in UNSUPPORTED_NOTICE_CODES:
                body["previousConditionNoticeCode"] = notice_code
    if (
        settings.chat_click_preference_enabled
        and not genre
        and actor
        and actor.kind == "MEMBER"
        and actor.user_id
    ):
        summary = await click_preference(app, actor.user_id, recommend_deadline)
        if summary is not None:
            body["clickPreference"] = summary
    try:
        async with asyncio.timeout(remaining(recommend_deadline)):
            await check_paid_call_start()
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
    plot_search = response.responseType == "RECOMMEND" and state["intent"] == "title_search"
    if genre and (response.responseType == "CONDITION_NOTICE" or plot_search):
        raise bad_response()
    if plot_search and "excludeWatched" in state["effectiveConditions"]:
        raise bad_response()
    code = response.messageCode
    if code in CHANGE_NOTICE_CODES:
        if previous is None or state != previous:
            raise bad_response()
        if code == "CONDITION_TARGET_UNSPECIFIED" and not body.get("previousChangeNotApplied"):
            raise bad_response()
    effective = state["effectiveConditions"]
    if (
        response.responseType == "RECOMMEND"
        and effective.get("excludeWatched")
        and actor is not None
        and (not split_watched or lookup)
    ):
        excluded.update(
            confirmed_watched if confirmed_watched is not None else await watched_content_ids(actor)
        )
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
    elif response.responseType == "CONDITION_NOTICE":
        reply = CONDITION_NOTICE_TEXT[response.messageCode]
        if response.metadata.ignoredConditions:
            reply += " " + TV_RUNTIME_NOTICE
    elif response.responseType == "CLARIFY":
        reply = response.notice
    else:
        reply = M1
        if cards:
            if plot_search:
                reply = PLOT_FOUND
            else:
                reply = M5 if response.messageCode == "M5" else "조건에 맞는 작품을 골랐어요."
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
    if response.responseType == "CONDITION_NOTICE":
        versions["messageCode"] = response.messageCode
    return {
        "replyText": reply,
        "recommendations": None
        if cards is None
        else [{"contentId": c["content"]["contentId"], "reason": c["reason"]} for c in cards],
        "aiGenerated": response.aiGenerated,
        "effectiveConditions": effective,
        "executionVersions": versions,
    }, cards
