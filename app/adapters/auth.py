from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated
from uuid import UUID

import jwt
from fastapi import Depends, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.config import get_settings
from app.errors import DomainError


@dataclass(frozen=True)
class Actor:
    actor_id: str
    kind: str
    user_id: str | None
    expires_at: datetime | None

    @property
    def subject_id(self) -> str:
        return self.user_id if self.kind == "MEMBER" else self.actor_id


def require_member(actor: Actor) -> None:
    if actor.kind != "MEMBER":
        raise DomainError(403, "AUTH_FORBIDDEN", "회원 로그인이 필요합니다")


bearer_scheme = HTTPBearer(scheme_name="UserBearer", bearerFormat="JWT", auto_error=False)


async def bearer_header(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Security(bearer_scheme)],
) -> str | None:
    return f"Bearer {credentials.credentials}" if credentials else None


async def actor_from_token(authorization: Annotated[str | None, Depends(bearer_header)] = None) -> Actor:
    if not authorization or not authorization.startswith("Bearer "):
        raise DomainError(401, "AUTH_UNAUTHORIZED", "로그인이 필요합니다")
    settings = get_settings()
    # These claims are a local test contract, deliberately disabled outside explicit fixture mode.
    if settings.auth_contract_mode != "local-fixture":
        raise DomainError(503, "COMMON_SERVICE_UNAVAILABLE", "인증 연동을 준비 중입니다")
    try:
        public_key = settings.jwt_public_key or Path(settings.jwt_public_key_file).read_text()
        claims = jwt.decode(
            authorization[7:],
            public_key,
            algorithms=["RS256"],
            issuer=settings.jwt_issuer,
            audience=settings.jwt_audience,
            options={"require": ["sub", "exp", "iat", "iss", "aud", "actorId", "kind"]},
        )
        actor_id = str(UUID(claims["actorId"]))
        if claims["sub"] != actor_id or claims["kind"] not in {"MEMBER", "GUEST"}:
            raise ValueError("invalid actor")
        user = str(UUID(claims["userId"])) if claims["kind"] == "MEMBER" else None
        expiry = datetime.fromtimestamp(claims["exp"], timezone.utc) if user is None else None
        return Actor(actor_id, claims["kind"], user, expiry)
    except jwt.ExpiredSignatureError:
        raise DomainError(401, "AUTH_TOKEN_EXPIRED", "토큰이 만료되었습니다") from None
    except (jwt.PyJWTError, ValueError, KeyError, TypeError, OSError):
        raise DomainError(401, "AUTH_UNAUTHORIZED", "인증 정보를 확인해 주세요") from None
