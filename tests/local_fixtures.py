"""Synthetic local fixtures only. Never import these IDs or keys into production."""

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import jwt
import psycopg
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

GENRES = ["00000000-0000-7000-8000-00000000000" + str(i) for i in (1, 2, 3)]
SYSTEM = "00000000-0000-7000-8000-000000000010"
CONTENT = "00000000-0000-7000-8000-000000000020"
OTT = "00000000-0000-7000-8000-000000000030"
ACTOR = "00000000-0000-7000-8000-000000000040"
USER = "00000000-0000-7000-8000-000000000050"


def keys():
    path = Path("/fixtures")
    path.mkdir(exist_ok=True)
    if not (path / "private.pem").exists() or not Path("/fixtures-public/public.pem").exists():
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        (path / "private.pem").write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
            )
        )
        (path / "private.pem").chmod(0o600)
        Path("/fixtures-public").mkdir(exist_ok=True)
        Path("/fixtures-public/public.pem").write_bytes(
            key.public_key().public_bytes(
                serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
            )
        )


def seed():
    url = os.environ["DATABASE_URL"].replace("postgresql+psycopg:", "postgresql:")
    if not url.split("/", 3)[-1].endswith("_test"):
        raise RuntimeError("Synthetic seed only supports an explicit _test database")
    with psycopg.connect(url) as conn:
        conn.execute(
            "INSERT INTO chat.personas(persona_id,kind,display_name,definition) VALUES (%s,'SYSTEM','로컬 추천',%s::jsonb) ON CONFLICT DO NOTHING",
            (
                SYSTEM,
                json.dumps({"description": "합성 시스템 페르소나", "personaInstructions": "local fixture"}),
            ),
        )


def token():
    now = datetime.now(timezone.utc)
    print(
        jwt.encode(
            {
                "sub": USER,
                "actor_id": ACTOR,
                "fid": "00000000-0000-7000-8000-000000000060",
                "typ": "access",
                "roles": ["USER"],
                "iat": now,
                "exp": now + timedelta(minutes=15),
                "iss": "ureka-auth",
            },
            Path("/fixtures/private.pem").read_text(),
            algorithm="RS256",
        )
    )


if __name__ == "__main__":
    import sys

    {"keys": keys, "seed": seed, "token": token}[sys.argv[1]]()
