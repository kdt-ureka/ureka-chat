import asyncio
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from pydantic import ValidationError

from app.adapters.auth import actor_from_token, require_member
from app.api.routes import Cleanup
from app.config import get_settings
from app.errors import DomainError


@pytest.fixture
def credentials(monkeypatch):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = (
        key.public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        .decode()
    )
    monkeypatch.setenv("AUTH_CONTRACT_MODE", "local-fixture")
    monkeypatch.setenv("JWT_PUBLIC_KEY", public)
    monkeypatch.setenv("JWT_ISSUER", "ureka-auth")
    get_settings.cache_clear()
    now = datetime.now(timezone.utc).timestamp()
    claims = dict(
        iss="ureka-auth",
        sub=str(uuid4()),
        actor_id=str(uuid4()),
        typ="access",
        fid=str(uuid4()),
        iat=now,
        exp=now + 900,
    )
    yield key, claims
    get_settings.cache_clear()


def decode(key, claims):
    return asyncio.run(actor_from_token("Bearer " + jwt.encode(claims, key, algorithm="RS256")))


def test_member_mapping_without_audience(credentials):
    key, claims = credentials
    actor = decode(key, claims)
    assert actor.actor_id == claims["actor_id"]
    assert actor.user_id == claims["sub"]
    assert actor.kind == "MEMBER" and actor.expires_at is None
    require_member(actor)
    assert decode(key, {**claims, "aud": "other-service"}) == actor


def test_guest_mapping_and_member_forbidden(credentials):
    key, claims = credentials
    claims.update(typ="guest", sub=claims["actor_id"])
    del claims["fid"]
    actor = decode(key, claims)
    assert actor.actor_id == claims["sub"] and actor.user_id is None
    assert actor.expires_at == datetime.fromtimestamp(claims["exp"], timezone.utc)
    with pytest.raises(DomainError) as error:
        require_member(actor)
    assert (error.value.status, error.value.code) == (403, "AUTH_FORBIDDEN")


@pytest.mark.parametrize(
    "field,value",
    [
        ("actor_id", None),
        ("actor_id", "bad"),
        ("fid", None),
        ("fid", "bad"),
        ("sub", "bad"),
        ("typ", "refresh"),
        ("typ", None),
        ("iss", "other"),
        ("iat", True),
        ("exp", "9999999999"),
    ],
)
def test_invalid_member_claims(credentials, field, value):
    key, claims = credentials
    claims[field] = value
    with pytest.raises(DomainError) as error:
        decode(key, claims)
    assert (error.value.status, error.value.code) == (401, "AUTH_UNAUTHORIZED")


@pytest.mark.parametrize("field", ["sub", "iss", "iat", "exp", "typ", "actor_id", "fid"])
def test_missing_member_claims(credentials, field):
    key, claims = credentials
    del claims[field]
    with pytest.raises(DomainError) as error:
        decode(key, claims)
    assert error.value.code == "AUTH_UNAUTHORIZED"


@pytest.mark.parametrize("change", ["mismatch", "null", "fid"])
def test_invalid_guest_claims(credentials, change):
    key, claims = credentials
    claims.update(typ="guest", sub=claims["actor_id"])
    if change != "fid":
        del claims["fid"]
    if change == "mismatch":
        claims["actor_id"] = str(uuid4())
    elif change == "null":
        claims["actor_id"] = None
    with pytest.raises(DomainError) as error:
        decode(key, claims)
    assert error.value.code == "AUTH_UNAUTHORIZED"


def test_expired_token(credentials):
    key, claims = credentials
    claims.update(iat=(datetime.now(timezone.utc) - timedelta(hours=1)).timestamp(), exp=1)
    with pytest.raises(DomainError) as error:
        decode(key, claims)
    assert error.value.code == "AUTH_TOKEN_EXPIRED"


def test_forged_or_wrong_algorithm(credentials):
    _, claims = credentials
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    tokens = [
        jwt.encode(claims, other, algorithm="RS256"),
        jwt.encode(claims, "synthetic-test-key-only-32-bytes-minimum", algorithm="HS256"),
    ]
    for token in tokens:
        with pytest.raises(DomainError) as error:
            asyncio.run(actor_from_token("Bearer " + token))
        assert error.value.code == "AUTH_UNAUTHORIZED"


def test_cleanup_actor_contract():
    member = dict(subjectKind="MEMBER", subjectId=str(uuid4()), actorId=str(uuid4()))
    assert str(Cleanup.model_validate(member).actorId) == member["actorId"]
    for invalid in [
        dict(subjectKind="MEMBER", subjectId=member["subjectId"]),
        {**member, "actorId": "bad"},
        {**member, "subjectKind": "GUEST"},
    ]:
        with pytest.raises(ValidationError):
            Cleanup.model_validate(invalid)
    assert Cleanup.model_validate({**member, "subjectKind": "GUEST", "actorId": member["subjectId"]})


def test_disabled_auth_remains_unavailable(credentials, monkeypatch):
    key, claims = credentials
    monkeypatch.setenv("AUTH_CONTRACT_MODE", "disabled")
    get_settings.cache_clear()
    with pytest.raises(DomainError) as error:
        decode(key, claims)
    assert (error.value.status, error.value.code) == (503, "COMMON_SERVICE_UNAVAILABLE")


@pytest.mark.parametrize("authorization", [None, "Bearer invalid", "Basic invalid"])
def test_missing_or_malformed_authorization(credentials, authorization):
    with pytest.raises(DomainError) as error:
        asyncio.run(actor_from_token(authorization))
    assert (error.value.status, error.value.code) == (401, "AUTH_UNAUTHORIZED")


def test_jwt_mode_accepts_auth_contract(credentials, monkeypatch):
    key, claims = credentials
    monkeypatch.setenv("AUTH_CONTRACT_MODE", "jwt")
    get_settings.cache_clear()
    assert decode(key, claims).user_id == claims["sub"]


@pytest.mark.parametrize("token_type", ["access", "guest"])
def test_actor_id_is_required_for_all_token_types(credentials, token_type):
    key, claims = credentials
    if token_type == "guest":
        claims.update(typ="guest", sub=claims["actor_id"])
        del claims["fid"]
    del claims["actor_id"]
    with pytest.raises(DomainError) as error:
        decode(key, claims)
    assert (error.value.status, error.value.code) == (401, "AUTH_UNAUTHORIZED")


@pytest.mark.parametrize("roles", [None, [], ["USER"], ["USER", "ADMIN"]])
def test_chat_does_not_use_roles_for_member_identity(credentials, roles):
    key, claims = credentials
    if roles is not None:
        claims["roles"] = roles
    assert decode(key, claims).user_id == claims["sub"]
