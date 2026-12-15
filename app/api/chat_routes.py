import asyncio
import json
import time
from collections.abc import AsyncIterator
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Header, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from starlette.responses import Response

from app.adapters.auth import require_member
from app.api.routes import CurrentActor, envelope
from app.errors import MESSAGES, DomainError
from app.schemas.chat import ConversationChatInput, ConversationTitleInput, GenreInput, WatchInput
from app.schemas.responses import (
    ERROR_RESPONSES,
    ChatReferenceData,
    ChatStateData,
    ConversationData,
    ConversationList,
    Envelope,
    IgnoredContentData,
    MessageList,
    RecommendationData,
    WatchData,
)
from app.services.chat import accept_chat, request_state
from app.services.dwell import VisitJudgmentInput, judge_visit
from app.services.history import conversation_detail, conversations, delete_conversation, messages
from app.services.preference_events import ignore_content
from app.services.recommendations import recommend
from app.services.usage import get_quota
from app.services.watch_clicks import watch_click
from app.types import JsonObject

router = APIRouter(prefix="/api/chat/v1", responses=ERROR_RESPONSES)


@router.post("/agent/judgments", responses={202: {"description": "Judgment in progress"}})
async def agent_judgment(request: Request, actor: CurrentActor, body: VisitJudgmentInput) -> JSONResponse:
    result, status = await judge_visit(request.app, actor, body)
    return envelope(request, result, status)


@router.post(
    "/agent/offers/{offer_id}/chat-requests",
    response_model=Envelope[ChatReferenceData],
    status_code=202,
    responses={200: {"description": "Existing Agent request reference"}},
)
async def agent_chat(request: Request, actor: CurrentActor, offer_id: UUID) -> JSONResponse:
    require_member(actor)
    data, replay = await accept_chat(actor, None, str(offer_id), app=request.app, offer_id=str(offer_id))
    if replay:
        return envelope(request, data)
    return envelope(
        request,
        {
            "chatRequest": {
                "chatRequestId": data["chatRequestId"],
                "conversationId": data["conversationId"],
                "status": "PROCESSING",
            }
        },
        202,
    )


@router.post("/recommendations", status_code=201, response_model=Envelope[RecommendationData])
async def genre_recommendation(
    request: Request,
    actor: CurrentActor,
    body: GenreInput,
    idempotency_key: Annotated[UUID, Header()],
) -> JSONResponse:
    return envelope(request, await recommend(request.app, actor, body, str(idempotency_key)), 201)


@router.get(
    "/conversations/{conversation_id}",
    response_model=Envelope[ConversationData],
    response_model_exclude_unset=True,
)
async def get_conversation(request: Request, actor: CurrentActor, conversation_id: UUID) -> JSONResponse:
    return envelope(request, await conversation_detail(actor, str(conversation_id)))


@router.patch(
    "/conversations/{conversation_id}",
    response_model=Envelope[ConversationData],
    response_model_exclude_unset=True,
)
async def rename_conversation(
    request: Request, actor: CurrentActor, conversation_id: UUID, body: ConversationTitleInput
) -> JSONResponse:
    return envelope(request, await conversation_detail(actor, str(conversation_id), title=body.title))


@router.get("/conversations", response_model=Envelope[ConversationList])
async def conversation_list(
    request: Request,
    actor: CurrentActor,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    cursor: str | None = None,
) -> JSONResponse:
    return envelope(request, await conversations(actor, limit, cursor))


@router.get("/conversations/{conversation_id}/messages", response_model=Envelope[MessageList])
async def message_list(
    request: Request,
    actor: CurrentActor,
    conversation_id: UUID,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    cursor: str | None = None,
) -> JSONResponse:
    return envelope(request, await messages(actor, str(conversation_id), limit, cursor))


@router.get("/chat-requests/{chat_request_id}", response_model=Envelope[ChatStateData])
async def state(request: Request, actor: CurrentActor, chat_request_id: UUID) -> JSONResponse:
    return envelope(request, {"chatRequest": await request_state(actor, str(chat_request_id))})


@router.put("/users/me/ignored-contents/{content_id}", response_model=Envelope[IgnoredContentData])
async def put_ignored_content(request: Request, actor: CurrentActor, content_id: UUID) -> JSONResponse:
    return envelope(request, await ignore_content(request.app, actor, str(content_id)))


@router.post("/contents/{content_id}/watch-clicks", status_code=201, response_model=Envelope[WatchData])
async def watch(
    request: Request,
    actor: CurrentActor,
    content_id: UUID,
    body: WatchInput,
    idempotency_key: Annotated[UUID, Header()],
) -> JSONResponse:
    return envelope(
        request,
        await watch_click(
            request.app,
            actor,
            str(content_id),
            str(body.ottProviderId),
            str(idempotency_key),
            recommendation_run=str(body.recommendationRunId) if body.recommendationRunId else None,
        ),
        201,
    )


@router.post(
    "/conversations/chat-requests",
    response_model=Envelope[ChatReferenceData],
    responses={
        200: {
            "description": "SSE events or completed idempotent request reference",
            "content": {"text/event-stream": {"schema": {"type": "string"}}},
        }
    },
)
async def chat(
    request: Request,
    actor: CurrentActor,
    body: ConversationChatInput,
    idempotency_key: Annotated[UUID, Header()],
) -> Response:
    accepted, replay = await accept_chat(actor, body, str(idempotency_key), app=request.app)
    if replay:
        return envelope(request, accepted)
    quota = (await get_quota(actor))["chatQuota"]
    identity = accepted["chatRequestId"]

    async def stream() -> AsyncIterator[str]:
        sequence = 0

        def event(name: str, data: JsonObject) -> str:
            nonlocal sequence
            sequence += 1
            return (
                f"id: {identity}:{sequence}\nevent: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
            )

        yield event(
            "accepted",
            {**accepted, "requestId": request.state.request_id, "quota": quota, "quotaCharged": True},
        )
        ping_at = time.monotonic()
        while not await request.is_disconnected():
            try:
                status = await request_state(actor, identity)
            except PoolTimeoutError:
                yield event(
                    "error",
                    {
                        "chatRequestId": identity,
                        "code": "COMMON_SERVICE_UNAVAILABLE",
                        "message": MESSAGES["COMMON_SERVICE_UNAVAILABLE"],
                        "quotaCharged": True,
                    },
                )
                return
            except DomainError:
                yield event(
                    "error",
                    {
                        "chatRequestId": identity,
                        "code": "AUTH_UNAUTHORIZED",
                        "message": "사용할 수 없는 요청입니다",
                        "quotaCharged": True,
                    },
                )
                return
            if status["status"] == "COMPLETED":
                assistant = status["assistantMessage"]
                yield event("delta", {"chatRequestId": identity, "text": assistant["text"]})
                if assistant["recommendation"] is not None:
                    yield event(
                        "result", {"chatRequestId": identity, "recommendation": assistant["recommendation"]}
                    )
                yield event(
                    "done",
                    {
                        "chatRequestId": identity,
                        "assistantMessageId": assistant["messageId"],
                        "quotaCharged": True,
                    },
                )
                return
            if status["status"] == "FAILED":
                yield event(
                    "error",
                    {"chatRequestId": identity, **status["error"], "quotaCharged": status["quotaCharged"]},
                )
                return
            if time.monotonic() - ping_at >= 15:
                yield ": ping\n\n"
                ping_at = time.monotonic()
            await asyncio.sleep(0.5)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@router.delete("/conversations/{conversation_id}", status_code=204)
async def remove_conversation(actor: CurrentActor, conversation_id: UUID) -> Response:
    await delete_conversation(actor, str(conversation_id))
    return Response(status_code=204)
