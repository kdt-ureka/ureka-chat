import copy
from uuid import uuid4

import httpx
import pytest

from app.main import app
from tests.integration.test_chat_flow import create_custom
from tests.integration.test_chat_flow import flow as flow_fixture
from tests.integration.test_persona_api import GENRES, SYSTEM

flow = flow_fixture


@pytest.mark.parametrize("name", ["가", "가" * 20, "  가이드  "])
def test_rename_preserves_preferences_and_history_without_providers(flow, name):
    client, headers, *_ = flow
    persona = create_custom(flow)
    chat = client.post(
        "/api/chat/v1/conversations/chat-requests",
        json={"conversationId": None, "text": "hello"},
        headers={**headers, "Idempotency-Key": str(uuid4())},
    )
    assert "event: done" in chat.text
    conversation = client.get("/api/chat/v1/conversations", headers=headers).json()["data"]
    cid = conversation["items"][0]["conversationId"]
    history = client.get(f"/api/chat/v1/conversations/{cid}/messages", headers=headers).json()["data"]
    before = client.get("/api/chat/v1/personas", headers=headers).json()["data"]["customPersona"]
    original = app.state.provider_transport
    calls = []

    def outage(request):
        calls.append(request)
        return httpx.Response(503)

    app.state.provider_transport = httpx.MockTransport(outage)
    try:
        response = client.patch(f"/api/chat/v1/personas/{persona}", json={"name": name}, headers=headers)
    finally:
        app.state.provider_transport = original
    assert response.status_code == 200
    expected = "가이드" if name.startswith("  ") else name
    after = response.json()["data"]["persona"]
    assert after == {**before, "name": expected}
    assert not calls
    assert client.get("/api/chat/v1/personas", headers=headers).json()["data"]["customPersona"] == after
    assert client.get(f"/api/chat/v1/conversations/{cid}/messages", headers=headers).json()["data"] == history


def test_edit_name_and_preferences_together(flow):
    client, headers, *_ = flow
    persona = create_custom(flow)
    preferences = {"genreIds": GENRES[::-1], "ottProviderIds": []}
    response = client.patch(
        f"/api/chat/v1/personas/{persona}", json={"name": "New", "preferences": preferences}, headers=headers
    )
    assert response.status_code == 200
    assert response.json()["data"]["persona"]["name"] == "New"
    assert response.json()["data"]["persona"]["preferences"]["genreIds"] == GENRES[::-1]


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"name": None},
        {"name": " "},
        {"name": "a" * 21},
        {"name": "\nname"},
        {"name": "name\r"},
        {"name": 1},
        {"name": "New", "preferences": None},
        {"extra": "New"},
        {"name": "New", "preferences": {"genreIds": [GENRES[0]] * 2, "ottProviderIds": []}},
    ],
)
def test_invalid_edit_does_not_change_persona(flow, body):
    client, headers, *_ = flow
    persona = create_custom(flow)
    before = copy.deepcopy(client.get("/api/chat/v1/personas", headers=headers).json()["data"])
    response = client.patch(f"/api/chat/v1/personas/{persona}", json=body, headers=headers)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "COMMON_INVALID_INPUT"
    assert client.get("/api/chat/v1/personas", headers=headers).json()["data"] == before


def test_rename_enforces_owner_member_and_custom(flow):
    client, headers, token, *_ = flow
    persona = create_custom(flow)
    path = f"/api/chat/v1/personas/{persona}"
    for auth, expected in [
        ({}, 401),
        ({"Authorization": "Bearer " + token("GUEST")}, 403),
        ({"Authorization": "Bearer " + token(actor_id=str(uuid4()), sub=str(uuid4()))}, 404),
    ]:
        response = client.patch(path, json={"name": "New"}, headers=auth)
        assert response.status_code == expected
    assert (
        client.patch(f"/api/chat/v1/personas/{SYSTEM}", json={"name": "New"}, headers=headers).status_code
        == 404
    )
