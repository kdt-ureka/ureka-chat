from importlib import import_module
from uuid import uuid4

import pytest

from tests.integration.test_chat_flow import GENRES, SYSTEM, create_custom, flow  # noqa: F401
from tests.integration.test_guest_genre_budget import guest_headers, submit


@pytest.mark.parametrize("route", ["genre", "chat"])
def test_guest_recommendations_denied_before_database(flow, monkeypatch, route):  # noqa: F811
    client, _, token, _, _, calls = flow
    headers = {**guest_headers(token), "Idempotency-Key": str(uuid4())}

    module = "recommendations" if route == "genre" else "chat"
    service = import_module(f"app.services.{module}")
    original_database = service.database
    database_calls = []

    def track_database():
        database_calls.append(True)
        return original_database()

    monkeypatch.setattr(service, "database", track_database)
    if route == "genre":
        response = client.post(
            "/api/chat/v1/recommendations",
            json={"personaId": SYSTEM, "genreIds": GENRES},
            headers=headers,
        )
    else:
        response = client.post(
            "/api/chat/v1/conversations/chat-requests",
            json={"conversationId": None, "text": "추천해 줘"},
            headers=headers,
        )
    assert response.status_code == 403, "AC-GUEST-RECOMMENDATION-403"
    assert response.json()["error"] == {
        "code": "CHAT_LOGIN_REQUIRED",
        "message": "추천을 이용하려면 로그인해 주세요.",
        "details": [],
    }, "AC-GUEST-RECOMMENDATION-CODE"
    assert not database_calls
    assert not calls


def test_guest_persona_creation_keeps_general_permission_error(flow):  # noqa: F811
    client, _, token, *_ = flow
    response = client.post(
        "/api/chat/v1/personas",
        json={"genreIds": GENRES},
        headers={**guest_headers(token), "Idempotency-Key": str(uuid4())},
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "AUTH_FORBIDDEN", "AC-GUEST-PERSONA-PERMISSION"


def test_member_recommendation_paths_remain_available(flow):  # noqa: F811
    client, headers, *_ = flow
    assert submit(client, headers).status_code == 201, "AC-MEMBER-RECOMMENDATION"
    create_custom(flow)
    response = client.post(
        "/api/chat/v1/conversations/chat-requests",
        json={"conversationId": None, "text": "추천해 줘"},
        headers={**headers, "Idempotency-Key": str(uuid4())},
    )
    assert "event: done" in response.text, "AC-MEMBER-RECOMMENDATION"
