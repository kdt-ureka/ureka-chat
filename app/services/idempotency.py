import hashlib
import json
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncConnection

from app.adapters.auth import Actor
from app.errors import DomainError, invalid
from app.ids import new_id
from app.types import JsonObject


def fingerprint(path: str, body: JsonObject) -> str:
    return hashlib.sha256(json.dumps([path, body], sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _key_params(actor: Actor, endpoint: str, path: str, key: str | None, body: JsonObject) -> dict[str, str]:
    try:
        UUID(key)
    except (ValueError, TypeError, AttributeError):
        raise invalid("Idempotency-Key UUID가 필요합니다") from None
    return {
        "actor": actor.actor_id,
        "endpoint": endpoint,
        "key": hashlib.sha256(key.encode()).hexdigest(),
        "hash": fingerprint(path, body),
    }


async def find_replay(
    connection: AsyncConnection, actor: Actor, endpoint: str, path: str, key: str | None, body: JsonObject
) -> RowMapping | None:
    """Check a live key before external I/O. The write transaction still calls begin_key."""
    params = _key_params(actor, endpoint, path, key, body)
    return await _existing_key(connection, params, lock=False, replay_processing=False)


async def _existing_key(
    connection: AsyncConnection, params: dict[str, str], *, lock: bool, replay_processing: bool
) -> RowMapping | None:
    # PROCESSING keys retain their existing semantics even after expiration.
    suffix = " FOR UPDATE" if lock else " AND (expires_at>CURRENT_TIMESTAMP OR status='PROCESSING')"
    existing = (
        (
            await connection.execute(
                text(
                    "SELECT * FROM chat.idempotency_keys WHERE actor_id=:actor AND endpoint_key=:endpoint AND key_hash=:key"
                    + suffix
                ),
                params,
            )
        )
        .mappings()
        .first()
    )
    if existing is None:
        return None
    if existing["request_hash"] != params["hash"]:
        raise DomainError(409, "COMMON_IDEMPOTENCY_CONFLICT", "요청 내용이 다릅니다")
    if existing["status"] in {"COMPLETED", "FAILED"} or replay_processing:
        return existing
    raise DomainError(409, "CHAT_REQUEST_IN_PROGRESS", "답변을 생성 중입니다")


async def begin_key(
    connection: AsyncConnection,
    actor: Actor,
    endpoint: str,
    path: str,
    key: str | None,
    body: JsonObject,
    persona: str | None = None,
    *,
    replay_processing: bool = False,
) -> tuple[str, RowMapping | None]:
    params = _key_params(actor, endpoint, path, key, body)
    await connection.execute(
        text(
            "DELETE FROM chat.idempotency_keys WHERE actor_id=:actor AND endpoint_key=:endpoint "
            "AND key_hash=:key AND expires_at<=CURRENT_TIMESTAMP AND status<>'PROCESSING'"
        ),
        params,
    )
    existing = await _existing_key(connection, params, lock=True, replay_processing=replay_processing)
    if existing is not None:
        return str(existing["idempotency_id"]), existing
    identity = new_id()
    await connection.execute(
        text(
            "INSERT INTO chat.idempotency_keys(idempotency_id,actor_id,endpoint_key,key_hash,request_hash,scope_persona_id,expires_at) "
            "VALUES (:id,:actor,:endpoint,:key,:hash,:persona,CURRENT_TIMESTAMP + interval '24 hours')"
        ),
        {**params, "id": identity, "persona": persona},
    )
    return identity, None


async def finish_key(
    connection: AsyncConnection, identity: str, status: str, http_status: int, response: JsonObject
) -> None:
    await connection.execute(
        text(
            "UPDATE chat.idempotency_keys SET status=:status,http_status=:http,response_snapshot=CAST(:response AS jsonb) "
            "WHERE idempotency_id=:id"
        ),
        {"status": status, "http": http_status, "response": json.dumps(response), "id": identity},
    )
