import asyncio
import json
from contextlib import AsyncExitStack
from datetime import datetime, timedelta, timezone

from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncConnection

from app.adapters.ai import PersonaProfile, generate
from app.adapters.auth import Actor, require_member
from app.adapters.providers import validate_preferences
from app.errors import DomainError, not_found
from app.ids import new_id
from app.repositories.actors import ensure_actor
from app.repositories.database import database
from app.repositories.preferences import active_ott_ids
from app.schemas.personas import PreferenceEdit, Preferences
from app.services.idempotency import begin_key, finish_key
from app.services.paid_calls import ensure_paid_calls_allowed
from app.types import JsonObject


def serialize_persona(row: RowMapping) -> JsonObject:
    return {
        "personaId": str(row["persona_id"]),
        "type": row["kind"],
        "name": row["display_name"],
        "description": row["definition"].get("description", ""),
        "preferences": (
            {"countryCodes": [], **row["definition"].get("preferences", {})}
            if row["kind"] == "CUSTOM"
            else None
        ),
    }


async def owned_persona(
    connection: AsyncConnection, actor: Actor, identity: str, *, for_update: bool = False
) -> RowMapping:
    row = (
        (
            await connection.execute(
                text(
                    "SELECT * FROM chat.personas WHERE persona_id=:id AND (kind='SYSTEM' OR owner_actor_id=:actor)"
                    + (" FOR UPDATE" if for_update else "")
                ),
                {"id": identity, "actor": actor.actor_id},
            )
        )
        .mappings()
        .first()
    )
    if not row:
        raise not_found()
    return row


async def list_personas(actor: Actor) -> JsonObject:
    async with database() as conn:
        await ensure_actor(conn, actor)
        rows = (
            (
                await conn.execute(
                    text(
                        "SELECT * FROM chat.personas WHERE kind='SYSTEM' OR owner_actor_id=:actor ORDER BY persona_id"
                    ),
                    {"actor": actor.actor_id},
                )
            )
            .mappings()
            .all()
        )
        selected_otts = await active_ott_ids(conn, actor)
    for row in rows:
        if row["kind"] == "CUSTOM":
            row["definition"]["preferences"] = {
                **row["definition"].get("preferences", {}),
                "ottProviderIds": selected_otts,
            }
    return {
        "systemPersonas": [serialize_persona(x) for x in rows if x["kind"] == "SYSTEM"],
        "customPersona": next((serialize_persona(x) for x in rows if x["kind"] == "CUSTOM"), None),
    }


async def create_persona(
    app: FastAPI, actor: Actor, body: Preferences, key: str | None
) -> tuple[JsonObject, int]:
    require_member(actor)
    try:
        async with asyncio.timeout(15), app.state.persona_creations:
            return await _create_persona(app, actor, body, key)
    except TimeoutError:
        raise DomainError(504, "AI_TIMEOUT", "") from None


async def _create_persona(
    app: FastAPI, actor: Actor, body: Preferences, key: str | None
) -> tuple[JsonObject, int]:
    async with AsyncExitStack() as metrics, database() as conn:
        await ensure_actor(conn, actor)
        preferences = body.model_dump()
        # Preserve the fingerprint used before countryCodes existed for an empty selection.
        fingerprint_body = preferences if body.countryCodes else body.model_dump(exclude={"countryCodes"})
        identity, existing = await begin_key(
            conn, actor, "POST /personas", "/personas", key, fingerprint_body
        )
        if existing:
            response = existing["response_snapshot"]
            response["persona"]["preferences"].setdefault("countryCodes", [])
            return response, existing["http_status"]
        has_preferences = any(preferences.values())
        if has_preferences:
            await validate_preferences(app, body)
        exists = await conn.scalar(
            text("SELECT 1 FROM chat.personas WHERE owner_user_id=:user"), {"user": actor.user_id}
        )
        if exists:
            raise DomainError(409, "PERSONA_CUSTOM_EXISTS", "이미 커스텀 페르소나가 있습니다")
        if has_preferences:
            await ensure_paid_calls_allowed(conn)
            profile = await generate(
                app,
                "persona",
                {"preferences": fingerprint_body},
                PersonaProfile,
                datetime.now(timezone.utc) + timedelta(seconds=15),
                deferred_metrics=metrics,
            )
        else:
            profile = {
                "name": "유레카",
                "description": "지금 보고 싶은 작품을 함께 찾아드려요.",
                "personaInstructions": "저장된 취향을 추측하지 말고 사용자가 요청한 조건에 맞춰 추천한다.",
            }
        if (
            any(
                not isinstance(profile.get(k), str) or not profile[k].strip()
                for k in ("name", "description", "personaInstructions")
            )
            or len(profile["name"]) > 20
            or "\n" in profile["name"]
            or "\r" in profile["name"]
        ):
            raise DomainError(502, "AI_UPSTREAM_ERROR", "페르소나를 생성하지 못했습니다")
        persona = new_id()
        definition = {**profile, "preferences": preferences}
        await conn.execute(
            text(
                "INSERT INTO chat.personas(persona_id,owner_actor_id,owner_user_id,kind,display_name,definition) "
                "VALUES (:id,:actor,:user,'CUSTOM',:name,CAST(:definition AS jsonb))"
            ),
            {
                "id": persona,
                "actor": actor.actor_id,
                "user": actor.user_id,
                "name": profile["name"],
                "definition": json.dumps(definition),
            },
        )
        await save_otts(conn, actor, body.ottProviderIds)
        result = {"persona": serialize_persona(await owned_persona(conn, actor, persona))}
        await finish_key(conn, identity, "COMPLETED", 201, result)
        return result, 201


async def save_otts(conn: AsyncConnection, actor: Actor, providers: list[str]) -> None:
    await conn.execute(
        text("DELETE FROM chat.user_ott_providers WHERE user_id=:user"), {"user": actor.user_id}
    )
    for provider in providers:
        await conn.execute(
            text(
                "INSERT INTO chat.user_ott_providers(actor_id,user_id,ott_provider_id) VALUES (:actor,:user,:provider)"
            ),
            {"actor": actor.actor_id, "user": actor.user_id, "provider": provider},
        )


async def edit_preferences(app: FastAPI, actor: Actor, identity: str, body: PreferenceEdit) -> JsonObject:
    require_member(actor)
    if body.preferences is not None:
        await validate_preferences(app, body.preferences)
    async with database() as conn:
        await ensure_actor(conn, actor)
        persona = await owned_persona(conn, actor, identity, for_update=True)
        if persona["kind"] != "CUSTOM":
            raise not_found()
        definition = dict(persona["definition"])
        if body.preferences is None:
            definition["preferences"] = {
                **definition.get("preferences", {}),
                "ottProviderIds": await active_ott_ids(conn, actor),
            }
        if body.preferences is not None:
            prefs = body.preferences.model_dump()
            saved = definition.get("preferences", {})
            for field in ("eraIds", "countryCodes"):
                if field not in body.preferences.model_fields_set:
                    prefs[field] = saved.get(field, [])
            definition["preferences"] = prefs
            await save_otts(conn, actor, prefs["ottProviderIds"])
        name = body.name if body.name is not None else persona["display_name"]
        if body.name is not None:
            definition["name"] = name
        await conn.execute(
            text(
                "UPDATE chat.personas SET display_name=:name,definition=CAST(:definition AS jsonb) WHERE persona_id=:id"
            ),
            {"name": name, "definition": json.dumps(definition), "id": identity},
        )
        return {"persona": serialize_persona(await owned_persona(conn, actor, identity))}
