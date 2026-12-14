import asyncio
import json
from datetime import datetime, timedelta, timezone

from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.engine import RowMapping

from app.adapters.auth import Actor, require_recommendation_member
from app.adapters.providers import supported_ott_ids, validate_conditions, validate_preferences
from app.errors import DomainError
from app.ids import new_id
from app.repositories.actors import ensure_actor, lock_subject
from app.repositories.database import database
from app.schemas.chat import GenreInput
from app.services.context import snapshot
from app.services.idempotency import begin_key, find_replay, finish_key
from app.services.paid_calls import ensure_paid_calls_allowed
from app.services.personas import owned_persona
from app.services.results import resolve_result, save_result
from app.services.stored_results import stored_response
from app.services.usage import charge, charge_guest_budget
from app.types import JsonObject


def _replay(existing: RowMapping) -> JsonObject:
    if existing["status"] == "FAILED":
        error = (existing["response_snapshot"] or {}).get("error", {})
        raise DomainError(
            existing["http_status"],
            error.get("code", "COMMON_SERVICE_UNAVAILABLE"),
            error.get("message", "추천 요청이 실패했습니다"),
        )
    return stored_response(existing["response_snapshot"])


async def recommend(app: FastAPI, actor: Actor, body: GenreInput, key: str | None) -> JsonObject:
    require_recommendation_member(actor)
    started = datetime.now(timezone.utc)
    endpoint = "POST /recommendations"
    path = "/recommendations"
    payload = body.model_dump(exclude_unset=True)
    async with database() as conn:
        await lock_subject(conn, actor)
        await owned_persona(conn, actor, body.personaId)
        existing = await find_replay(conn, actor, endpoint, path, key, payload)
        if existing is not None:
            await ensure_actor(conn, actor)
            return _replay(existing)
        await ensure_paid_calls_allowed(conn)

    catalogs = await validate_preferences(app, body)
    await validate_conditions(app, body)
    final_genres = body.finalOverrides.genreIds
    if final_genres is not None and len(final_genres) < 3:
        raise DomainError(400, "COMMON_INVALID_INPUT", "장르를 3개 이상 선택해 주세요")

    async with database() as conn:
        await ensure_actor(conn, actor)
        persona = await owned_persona(conn, actor, body.personaId)
        identity, existing = await begin_key(conn, actor, endpoint, path, key, payload, body.personaId)
        if existing is not None:
            return _replay(existing)
        await ensure_paid_calls_allowed(conn)
        snap = await snapshot(
            conn,
            actor,
            persona,
            body=payload,
            previous=body.previousRecommendationId,
        )
        snap["requestKind"] = "GENRE"
        snap["idempotencyId"] = identity
        selected = snap["providerInput"]["preferences"].get("ottProviderIds", [])
        snap["selectedOttProviderIds"] = selected
        if selected:
            supported = supported_ott_ids(catalogs)
            snap["providerInput"]["preferences"]["ottProviderIds"] = [
                ott for ott in selected if ott in supported
            ]
        usage_date = await charge(conn, actor, "GENRE_RECOMMENDATION")
        if actor.kind == "GUEST":
            await charge_guest_budget(conn, usage_date)
        run = new_id()
        await conn.execute(
            text(
                "INSERT INTO chat.recommendation_runs(run_id,actor_id,persona_id,input_snapshot) VALUES (:id,:actor,:persona,CAST(:snapshot AS jsonb))"
            ),
            {"id": run, "actor": actor.actor_id, "persona": body.personaId, "snapshot": json.dumps(snap)},
        )
    try:
        async with asyncio.timeout(max(0.001, 15 - (datetime.now(timezone.utc) - started).total_seconds())):
            result, cards = await resolve_result(app, snap, started + timedelta(seconds=15), actor)
            if cards is None:
                raise DomainError(503, "COMMON_SERVICE_UNAVAILABLE", "추천 결과를 불러올 수 없습니다")
            async with database() as conn:
                await ensure_actor(conn, actor)
                response = {
                    "recommendation": await save_result(
                        conn, actor, body.personaId, snap, result, cards, run_id=run
                    )
                }
                await finish_key(conn, identity, "COMPLETED", 201, response)
            return response
    except (DomainError, TimeoutError) as exc:
        failure = (
            exc
            if isinstance(exc, DomainError)
            else DomainError(504, "AI_TIMEOUT", "추천 시간이 초과되었습니다")
        )
        async with database() as conn:
            await conn.execute(
                text(
                    "UPDATE chat.recommendation_runs SET status='FAILED',completed_at=CURRENT_TIMESTAMP WHERE run_id=:id AND status='PROCESSING'"
                ),
                {"id": run},
            )
            await finish_key(
                conn,
                identity,
                "FAILED",
                failure.status,
                {"error": {"code": failure.code, "message": failure.message}},
            )
        raise failure from None
