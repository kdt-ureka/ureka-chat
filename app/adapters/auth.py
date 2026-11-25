from dataclasses import dataclass
from datetime import datetime, timezone
from math import isfinite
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


def require_recommendation_member(actor: Actor) -> None:
    if actor.kind == "GUEST":
        raise DomainError(403, "CHAT_LOGIN_REQUIRED", "추천을 이용하려면 로그인해 주세요.")


bearer_scheme = HTTPBearer(scheme_name="UserBearer", bearerFormat="JWT", auto_error=False)


async def bearer_header(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Security(bearer_scheme)],
) -> str | None:
    return f"Bearer {credentials.credentials}" if credentials else None


async def actor_from_token(authorization: Annotated[str | None, Depends(bearer_header)] = None) -> Actor:
    if not authorization or not authorization.startswith("Bearer "):
        raise DomainError(401, "AUTH_UNAUTHORIZED", "로그인이 필요합니다")
    settings = get_settings()
    if settings.auth_contract_mode not in {"jwt", "local-fixture"}:
        raise DomainError(503, "COMMON_SERVICE_UNAVAILABLE", "인증 연동을 준비 중입니다")
    if not settings.jwt_public_key and not settings.jwt_public_key_file:
        raise DomainError(503, "COMMON_SERVICE_UNAVAILABLE", "인증 키 설정이 필요합니다")
    try:
        public_key = settings.jwt_public_key or Path(settings.jwt_public_key_file).read_text()
        claims = jwt.decode(
            authorization[7:],
            public_key,
            algorithms=["RS256"],
            issuer=settings.jwt_issuer,
            options={"require": ["sub", "actor_id", "exp", "iat", "iss", "typ"], "verify_aud": False},
        )
        for field in ("iat", "exp"):
            if type(claims[field]) not in (int, float) or not isfinite(claims[field]):
                raise ValueError("invalid timestamp")
        subject = str(UUID(claims["sub"]))
        token_type = claims["typ"]
        if token_type == "access":
            actor_id = str(UUID(claims["actor_id"]))
            UUID(claims["fid"])
            user, kind = subject, "MEMBER"
        elif token_type == "guest":
            actor_id = str(UUID(claims["actor_id"]))
            if actor_id != subject or "fid" in claims:
                raise ValueError("invalid guest")
            user, kind = None, "GUEST"
        else:
            raise ValueError("invalid token type")
        expiry = datetime.fromtimestamp(claims["exp"], timezone.utc) if user is None else None
        return Actor(actor_id, kind, user, expiry)
    except jwt.ExpiredSignatureError:
        raise DomainError(401, "AUTH_TOKEN_EXPIRED", "토큰이 만료되었습니다") from None
    except (jwt.PyJWTError, ValueError, KeyError, TypeError, AttributeError, OverflowError, OSError):
        raise DomainError(401, "AUTH_UNAUTHORIZED", "인증 정보를 확인해 주세요") from None
