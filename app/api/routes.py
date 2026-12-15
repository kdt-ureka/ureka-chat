from hmac import compare_digest
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, model_validator

from app.adapters.auth import Actor, actor_from_token
from app.config import get_settings
from app.errors import DomainError, invalid
from app.schemas.personas import OttEdit, PreferenceEdit, Preferences
from app.schemas.responses import (
    ERROR_RESPONSES,
    ActivityData,
    Envelope,
    PersonaData,
    PersonaList,
    PreferencesData,
    QuotaData,
)
from app.services.cleanup import cleanup_subject
from app.services.mypage import activity, edit_otts, preferences
from app.services.personas import create_persona, edit_preferences, list_personas
from app.services.rating_eligibility import rating_candidates, rating_eligibility
from app.services.usage import get_quota
from app.types import JsonObject

router = APIRouter(prefix="/api/chat/v1", responses=ERROR_RESPONSES)
internal = APIRouter(prefix="/internal/v1", responses=ERROR_RESPONSES)
CurrentActor = Annotated[Actor, Depends(actor_from_token)]


def envelope(request: Request, data: JsonObject, status: int = 200) -> JSONResponse:
    payload = {"data": data, "meta": {"requestId": request.state.request_id}}
    route = request.scope["route"]
    model = route.response_model
    if model is not None:
        payload = model.model_validate(payload).model_dump(
            mode="json", exclude_unset=route.response_model_exclude_unset
        )
    return JSONResponse(payload, status_code=status)


@router.get("/personas", response_model=Envelope[PersonaList])
async def personas(request: Request, actor: CurrentActor) -> JSONResponse:
    return envelope(request, await list_personas(actor))


@router.post("/personas", status_code=201, response_model=Envelope[PersonaData])
async def create(
    request: Request,
    actor: CurrentActor,
    body: Preferences,
    idempotency_key: Annotated[UUID, Header()],
) -> JSONResponse:
    data, status = await create_persona(request.app, actor, body, str(idempotency_key))
    return envelope(request, data, status)


@router.patch("/personas/{persona_id}", response_model=Envelope[PersonaData])
async def edit(request: Request, actor: CurrentActor, persona_id: UUID, body: PreferenceEdit) -> JSONResponse:
    return envelope(request, await edit_preferences(request.app, actor, str(persona_id), body))


@router.get("/message-quota", response_model=Envelope[QuotaData])
async def quota(request: Request, actor: CurrentActor) -> JSONResponse:
    return envelope(request, await get_quota(actor))


class Cleanup(BaseModel):
    model_config = ConfigDict(extra="forbid")
    subjectKind: Literal["MEMBER", "GUEST"]
    subjectId: UUID
    actorId: UUID

    @model_validator(mode="after")
    def validate_guest_actor(self) -> "Cleanup":
        if self.subjectKind == "GUEST" and self.subjectId != self.actorId:
            raise ValueError("guest subjectId must equal actorId")
        return self


async def internal_auth(x_internal_token: Annotated[str | None, Header()] = None) -> None:
    expected = get_settings().internal_service_token
    if not expected or not x_internal_token or not compare_digest(x_internal_token, expected):
        raise DomainError(401, "AUTH_UNAUTHORIZED", "인증 정보를 확인해 주세요")


@internal.put(
    "/subject-cleanups/{cleanup_request_id}", status_code=204, dependencies=[Depends(internal_auth)]
)
async def cleanup(cleanup_request_id: UUID, body: Cleanup) -> Response:
    await cleanup_subject(str(cleanup_request_id), body.subjectKind, str(body.subjectId))
    return Response(status_code=204)


def _rating_identifier(value: str) -> str:
    try:
        return str(UUID(value))
    except ValueError:
        raise invalid() from None


@internal.get(
    "/actors/{actor_id}/contents/{content_id}/rating-eligibility", dependencies=[Depends(internal_auth)]
)
async def check_rating_eligibility(actor_id: str, content_id: str) -> dict[str, bool]:
    return {
        "eligible": await rating_eligibility(_rating_identifier(actor_id), _rating_identifier(content_id))
    }


@internal.get("/actors/{actor_id}/rating-eligible-contents", dependencies=[Depends(internal_auth)])
async def list_rating_candidates(actor_id: str, cursor: str | None = None) -> JsonObject:
    return await rating_candidates(_rating_identifier(actor_id), cursor)


@router.get("/users/me/activity", response_model=Envelope[ActivityData])
async def my_activity(request: Request, actor: CurrentActor) -> JSONResponse:
    return envelope(request, await activity(actor))


@router.get("/users/me/preferences", response_model=Envelope[PreferencesData])
async def my_preferences(request: Request, actor: CurrentActor) -> JSONResponse:
    return envelope(request, await preferences(actor))


@router.patch("/users/me/preferences", response_model=Envelope[PreferencesData])
async def patch_my_preferences(request: Request, actor: CurrentActor, body: OttEdit) -> JSONResponse:
    return envelope(request, await edit_otts(request.app, actor, body))
