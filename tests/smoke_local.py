"""Real local HTTP smoke: python -m tests.smoke_local in fixture-token service."""

import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import httpx
import jwt

from tests.local_fixtures import GENRES, SYSTEM


def main():
    actor, user = str(uuid4()), str(uuid4())
    now = datetime.now(timezone.utc)
    token = jwt.encode(
        {
            "sub": actor,
            "actorId": actor,
            "userId": user,
            "kind": "MEMBER",
            "iat": now,
            "exp": now + timedelta(minutes=15),
            "iss": "ureka-local",
            "aud": "ureka-chat",
        },
        Path("/fixtures/private.pem").read_text(),
        algorithm="RS256",
    )
    with httpx.Client(
        base_url="http://api:8080", headers={"Authorization": "Bearer " + token}, timeout=20
    ) as client:
        assert client.get("/readyz").status_code == 200
        response = client.get("/api/chat/v1/personas")
        response.raise_for_status()
        persona = response.json()["data"]["customPersona"]
        if persona is None:
            response = client.post(
                "/api/chat/v1/personas", json={"genreIds": GENRES}, headers={"Idempotency-Key": str(uuid4())}
            )
            response.raise_for_status()
            persona = response.json()["data"]["persona"]
        events = []
        accepted = None
        with client.stream(
            "POST",
            f"/api/chat/v1/personas/{persona['personaId']}/chat-requests",
            json={"text": "로컬 추천"},
            headers={"Idempotency-Key": str(uuid4())},
        ) as response:
            response.raise_for_status()
            for line in response.iter_lines():
                if line.startswith("event: "):
                    events.append(line[7:])
                if line.startswith("data: ") and accepted is None:
                    accepted = json.loads(line[6:])
        assert events == ["accepted", "delta", "result", "done"], events
        state = client.get("/api/chat/v1/chat-requests/" + accepted["chatRequestId"]).json()["data"][
            "chatRequest"
        ]
        assert state["status"] == "COMPLETED"
        response = client.post(
            "/api/chat/v1/recommendations",
            json={"personaId": SYSTEM, "genreIds": GENRES},
            headers={"Idempotency-Key": str(uuid4())},
        )
        assert response.status_code == 201
        recommendation = response.json()["data"]["recommendation"]
        assert recommendation["createdAt"].endswith("+09:00")
        assert set(recommendation["items"][0]) == {"content", "reason", "watchProviders", "externalRating"}
        method = client.get("/api/chat/v1/recommendations")
        assert method.status_code == 405 and method.json()["error"]["code"] == "COMMON_METHOD_NOT_ALLOWED"
        # Keep the provider waiting until the real client socket is closed.
        with httpx.Client(
            base_url="http://providers:8080", headers={"X-Internal-Token": "local-fixture-internal-only"}
        ) as provider:
            provider.post("/fixture/reset").raise_for_status()
            accepted = None
            with client.stream(
                "POST",
                f"/api/chat/v1/personas/{persona['personaId']}/chat-requests",
                json={"text": "disconnect-fixture"},
                headers={"Idempotency-Key": str(uuid4())},
            ) as stream:
                stream.raise_for_status()
                for line in stream.iter_lines():
                    if line.startswith("data: "):
                        accepted = json.loads(line[6:])
                        break
                for _ in range(100):
                    if provider.get("/fixture/entered").json()["entered"]:
                        break
                    time.sleep(0.01)
                else:
                    raise RuntimeError("Provider did not receive accepted task")
            path = "/api/chat/v1/chat-requests/" + accepted["chatRequestId"]
            assert client.get(path).json()["data"]["chatRequest"]["status"] == "PROCESSING"
            provider.post("/fixture/release").raise_for_status()
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                state = client.get(path).json()["data"]["chatRequest"]
                if state["status"] == "COMPLETED":
                    break
                if state["status"] == "FAILED":
                    raise RuntimeError("Disconnected task failed: " + state["error"]["code"])
                time.sleep(0.02)
            else:
                raise RuntimeError("Disconnected accepted task did not complete")
        cleanup = client.put(
            "/internal/v1/subject-cleanups/" + str(uuid4()),
            json={"subjectKind": "MEMBER", "subjectId": user},
            headers={"X-Internal-Token": "local-fixture-internal-only"},
        )
        assert cleanup.status_code == 204
    print(
        "PASS real HTTP: readiness, JWT, persona, separate worker, SSE, recovery, genre recommendation, disconnect continuation"
    )


if __name__ == "__main__":
    main()
