import asyncio
import json
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from app.adapters import dwell_agent
from app.adapters.dwell_agent import ClickedPerson, OpenedContent, VisitSignals
from app.config import get_settings


def test_dwell_judgment_sends_normalized_signals(monkeypatch):
    content_id = uuid4()
    signals = VisitSignals(
        openedContents=[
            OpenedContent(contentId=content_id, source="PERSON", personId="123"),
            OpenedContent(contentId=content_id, source="SEARCH"),
        ],
        clickedPeople=[ClickedPerson(personId="123", count=1), ClickedPerson(personId="123", count=2)],
        searchCount=2,
    )

    def respond(request):
        assert str(request.url) == "http://agent:8080/internal/v1/dwell-judgments"
        assert request.headers["X-Internal-Token"] == "test-token"
        assert request.headers["X-Request-Id"]
        assert json.loads(request.content) == {
            "openedContents": [{"contentId": str(content_id), "source": "PERSON", "personId": "123"}],
            "clickedPeople": [{"personId": "123", "count": 3}],
            "searchCount": 2,
        }
        return httpx.Response(
            200,
            json={
                "action": "RECOMMEND",
                "keyword": {"type": "PERSON", "name": "강동원", "personId": "123"},
                "reasonCode": "JUDGED",
                "metadata": {"promptVersion": "v1", "modelVersion": "v1"},
            },
        )

    monkeypatch.setattr(get_settings(), "internal_service_token", "test-token")
    app = FastAPI()
    app.state.provider_transport = httpx.MockTransport(respond)
    result = asyncio.run(dwell_agent.request_dwell_judgment(app, signals))
    assert result is not None
    assert result.keyword is not None
    assert result.keyword.personId == "123"


def test_dwell_judgment_sends_latest_50_opened_contents_in_order(monkeypatch):
    content_ids = [uuid4() for _ in range(53)]
    signals = VisitSignals(
        openedContents=[OpenedContent(contentId=content_id, source="SEARCH") for content_id in content_ids],
        clickedPeople=[],
        searchCount=0,
    )

    def respond(request):
        contents = json.loads(request.content)["openedContents"]
        assert [item["contentId"] for item in contents] == [
            str(content_id) for content_id in content_ids[-50:]
        ]
        return httpx.Response(
            200,
            json={
                "action": "NONE",
                "reasonCode": "JUDGED",
                "metadata": {"promptVersion": "v1", "modelVersion": "v1"},
            },
        )

    monkeypatch.setattr(get_settings(), "internal_service_token", "test-token")
    app = FastAPI()
    app.state.provider_transport = httpx.MockTransport(respond)
    result = asyncio.run(dwell_agent.request_dwell_judgment(app, signals))
    assert result is not None
    assert result.action == "NONE"


@pytest.mark.parametrize("failure", ["400", "connection", "deadline", "schema"])
def test_dwell_judgment_fails_without_retry(monkeypatch, failure):
    calls = 0

    async def respond(request):
        nonlocal calls
        calls += 1
        if failure == "connection":
            raise httpx.ConnectError("offline", request=request)
        if failure == "deadline":
            await asyncio.sleep(1)
        if failure == "400":
            return httpx.Response(400)
        return httpx.Response(200, json={"action": "RECOMMEND", "metadata": {}})

    monkeypatch.setattr(get_settings(), "internal_service_token", "test-token")
    monkeypatch.setattr(dwell_agent, "JUDGMENT_TIMEOUT_SECONDS", 0.05)
    app = FastAPI()
    app.state.provider_transport = httpx.MockTransport(respond)
    signals = VisitSignals(openedContents=[], clickedPeople=[], searchCount=0)
    assert asyncio.run(dwell_agent.request_dwell_judgment(app, signals)) is None
    assert calls == 1
