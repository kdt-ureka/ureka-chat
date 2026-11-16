import asyncio
import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from app.config import get_settings
from app.errors import DomainError
from app.services.results import resolve_result
from tests.rag_fixtures import rag_response


@pytest.fixture
def setup(monkeypatch):
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", "synthetic-token")
    monkeypatch.setenv("RECOMMEND_COMPLETION_RESERVE_SECONDS", "2")
    get_settings.cache_clear()
    app = FastAPI()
    calls = []
    snap = {
        "contextMessageIds": [],
        "providerInput": {
            "requestId": "synthetic-request",
            "text": "안녕",
            "preferences": {"genreIds": [], "ottProviderIds": [], "eraIds": []},
            "conditions": {},
            "excludedContentIds": [],
            "targetCount": 3,
            "personaInstructions": "private",
            "conversationMessages": [{"text": "private history"}],
            "personaType": "custom",
        },
        "screenConditions": {},
        "finalOverrides": {},
        "previousInterpretation": None,
    }
    response = rag_response(kind="OUT_OF_SCOPE")

    def transport(request):
        calls.append(request)
        if request.url.path == "/internal/v1/recommendations":
            return httpx.Response(200, json=response)
        return httpx.Response(500)

    app.state.provider_transport = httpx.MockTransport(transport)
    yield app, calls, snap, response
    get_settings.cache_clear()


def test_general_input_delegates_once_without_chat_ai(setup):
    app, calls, snap, _ = setup
    try:
        result, cards = asyncio.run(resolve_result(app, snap))
    except DomainError:
        result, cards = {}, None
    assert [x.url.path for x in calls] == ["/internal/v1/recommendations"], "RAG-NO-CHAT-AI"
    assert cards is None and "콘텐츠 추천" in result["replyText"], "RAG-FIXED-OUT-OF-SCOPE"
    body = json.loads(calls[0].content)
    assert set(body) == {
        "contractVersion",
        "requestId",
        "deadlineAt",
        "requestKind",
        "query",
        "preferences",
        "conditions",
        "finalOverrides",
        "previousInterpretation",
        "excludedContentIds",
        "targetCount",
    }, "RAG-NO-PRIVATE-CONTEXT"


def test_recommend_deadline_reserves_completion_time(setup):
    app, calls, snap, _ = setup
    deadline = datetime.now(timezone.utc) + timedelta(seconds=15)
    asyncio.run(resolve_result(app, snap, deadline))
    sent = datetime.fromisoformat(json.loads(calls[0].content)["deadlineAt"])
    assert (deadline - sent).total_seconds() == 2, "RAG-RESERVED-COMPLETION-BUDGET"


def test_missing_reserve_fails_before_upstream(setup, monkeypatch):
    app, calls, snap, _ = setup
    monkeypatch.delenv("RECOMMEND_COMPLETION_RESERVE_SECONDS")
    get_settings.cache_clear()
    with pytest.raises(DomainError) as exc:
        asyncio.run(resolve_result(app, snap))
    assert exc.value.status == 503 and not calls, "RAG-REQUIRED-RESERVE-CONFIG"


@pytest.mark.parametrize(
    "mutate",
    [
        lambda r: r.update(contractVersion="recommend-search-v2"),
        lambda r: r.update(shortage=True),
        lambda r: r.update(recommendations=[]),
        lambda r: r["interpretation"].update(schemaVersion="other"),
        lambda r: r.update(unrecognized=True),
        lambda r: r["metadata"].update(resultCount=True),
    ],
)
def test_invalid_response_is_upstream_error(setup, mutate):
    app, _, snap, response = setup
    mutate(response)
    with pytest.raises(DomainError) as exc:
        asyncio.run(resolve_result(app, snap))
    assert exc.value.status == 502, "RAG-STRICT-RESPONSE-CONTRACT"


def test_final_conditions_and_previous_state_are_separate(setup):
    app, calls, snap, _ = setup
    previous = rag_response()["interpretation"]
    previous["effectiveConditions"] = {"maxRuntimeMinutes": 30}
    snap.update(
        previousInterpretation=previous,
        screenConditions={"maxRuntimeMinutes": 90},
        finalOverrides={"maxRuntimeMinutes": 60},
    )
    asyncio.run(resolve_result(app, snap))
    body = json.loads(calls[0].content)
    assert body["conditions"] == {"maxRuntimeMinutes": 90}, "RAG-SCREEN-CONDITIONS-SEPARATE"
    assert body["finalOverrides"] == {"maxRuntimeMinutes": 60}
    assert body["previousInterpretation"] == previous


def test_genre_request_has_null_query(setup):
    app, calls, snap, _ = setup
    snap["requestKind"] = "GENRE"
    snap["screenConditions"] = {"genreIds": [str(uuid4()) for _ in range(3)]}
    asyncio.run(resolve_result(app, snap))
    body = json.loads(calls[0].content)
    assert body["requestKind"] == "GENRE" and body["query"] is None, "RAG-GENRE-SKIPS-INTERPRET"


def test_tv_runtime_ignored_requires_notice(setup):
    app, _, snap, response = setup
    response.clear()
    response.update(
        rag_response(
            [{"contentId": str(uuid4()), "reason": "근거", "evidence": ["overview"]} for _ in range(3)]
        )
    )
    response["interpretation"]["filters"] = {"media": "series"}
    response["metadata"]["ignoredConditions"] = [
        {"field": "filters.runtimeMin", "reason": "TV_RUNTIME_UNAVAILABLE"}
    ]
    with pytest.raises(DomainError) as exc:
        asyncio.run(resolve_result(app, snap))
    assert exc.value.status == 502, "RAG-TV-RUNTIME-NOTICE"


def test_inflight_recommend_is_cancelled_at_reserved_deadline(setup, monkeypatch):
    import time

    import app.services.rag_result as service

    app, calls, snap, response = setup

    async def delayed(*args, **kwargs):
        calls.append("recommend")
        await asyncio.sleep(0.4)
        return response

    monkeypatch.setattr(service, "call_provider", delayed)
    started = time.monotonic()
    with pytest.raises(DomainError) as exc:
        asyncio.run(resolve_result(app, snap, datetime.now(timezone.utc) + timedelta(seconds=2.05)))
    assert exc.value.code == "AI_TIMEOUT" and len(calls) == 1
    assert time.monotonic() - started < 0.25, "RAG-INFLIGHT-DEADLINE"
