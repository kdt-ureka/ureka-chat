import asyncio
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi import FastAPI

from app.adapters.ai import Answer, generate
from app.config import get_settings
from app.errors import DomainError


@pytest.fixture
def ai_app(monkeypatch):
    monkeypatch.setenv("AI_MODE", "local-fixture")
    monkeypatch.setenv("AI_API_KEY", "synthetic-only")
    get_settings.cache_clear()
    yield FastAPI()
    get_settings.cache_clear()


@pytest.mark.parametrize("attempts", [3, 4])
def test_ai_failure_attempt_limit(ai_app, monkeypatch, attempts):
    monkeypatch.setenv("AI_MAX_ATTEMPTS", str(attempts))
    get_settings.cache_clear()
    calls = []

    def transport(request):
        calls.append(request)
        return httpx.Response(503)

    ai_app.state.ai_transport = httpx.MockTransport(transport)
    with pytest.raises(DomainError) as error:
        asyncio.run(
            generate(ai_app, "answer", {}, Answer, datetime.now(timezone.utc) + timedelta(seconds=15))
        )
    assert error.value.code == "AI_UNAVAILABLE"
    assert len(calls) == attempts


@pytest.mark.parametrize("status,count", [(200, 1), (401, 1)])
def test_ai_success_and_permanent_failure_stop(ai_app, status, count):
    calls = []

    def transport(request):
        calls.append(request)
        return httpx.Response(
            status,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [{"text": json.dumps({"replyText": "hello", "recommendations": None})}]
                        }
                    }
                ]
            },
        )

    ai_app.state.ai_transport = httpx.MockTransport(transport)
    if status == 200:
        result = asyncio.run(
            generate(ai_app, "answer", {}, Answer, datetime.now(timezone.utc) + timedelta(seconds=15))
        )
        assert result["execution"]["attempts"] == 1
    else:
        with pytest.raises(DomainError):
            asyncio.run(
                generate(ai_app, "answer", {}, Answer, datetime.now(timezone.utc) + timedelta(seconds=15))
            )
    assert len(calls) == count


def test_ai_expired_deadline_makes_no_request(ai_app):
    calls = []
    ai_app.state.ai_transport = httpx.MockTransport(lambda r: calls.append(r))
    with pytest.raises(DomainError) as error:
        asyncio.run(generate(ai_app, "answer", {}, Answer, datetime.now(timezone.utc) - timedelta(seconds=1)))
    assert error.value.code == "AI_TIMEOUT"
    assert not calls


def test_ai_attempts_above_four_rejected(monkeypatch):
    monkeypatch.setenv("AI_MAX_ATTEMPTS", "5")
    get_settings.cache_clear()
    with pytest.raises(ValueError):
        get_settings()
    get_settings.cache_clear()


def test_ai_transient_failure_then_success_stops(ai_app):
    calls = []

    def transport(request):
        calls.append(request)
        if len(calls) < 2:
            return httpx.Response(503)
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [{"text": json.dumps({"replyText": "done", "recommendations": None})}]
                        }
                    }
                ]
            },
        )

    ai_app.state.ai_transport = httpx.MockTransport(transport)
    result = asyncio.run(
        generate(ai_app, "answer", {}, Answer, datetime.now(timezone.utc) + timedelta(seconds=15))
    )
    assert result["execution"]["attempts"] == len(calls) == 2


def test_ai_deadline_cancels_inflight_call(ai_app):
    class Slow(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            await asyncio.sleep(1)
            raise AssertionError("Deadline failed to cancel transport")

    ai_app.state.ai_transport = Slow()
    with pytest.raises(DomainError) as error:
        asyncio.run(
            generate(ai_app, "answer", {}, Answer, datetime.now(timezone.utc) + timedelta(milliseconds=20))
        )
    assert error.value.code == "AI_TIMEOUT"


def test_external_ai_omits_internal_trace_and_records_usage(ai_app, monkeypatch):
    from app import llm_metrics

    recorded = []

    async def record(stage, outcome, attempts, usage):
        recorded.append((stage, outcome, attempts, usage))

    monkeypatch.setattr(llm_metrics, "record_call", record)
    requests = []

    def transport(request):
        requests.append(request)
        assert "X-Request-Id" not in request.headers
        if len(requests) == 1:
            return httpx.Response(503)
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [{"text": json.dumps({"replyText": "ok", "recommendations": None})}]
                        }
                    }
                ],
                "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 3, "totalTokenCount": 15},
            },
        )

    ai_app.state.ai_transport = httpx.MockTransport(transport)
    asyncio.run(generate(ai_app, "answer", {}, Answer, datetime.now(timezone.utc) + timedelta(seconds=15)))
    assert recorded == [("answer", "success", 2, {"input": 10, "output": 3, "total": 15})]


@pytest.mark.parametrize("invalid", ["missing", "duplicate", "unknown", "blank", "null", "blank_reply"])
def test_answer_semantic_error_retries_with_one_budget(ai_app, invalid):
    ids = ["first", "second", "third"]
    good = [{"contentId": identity, "reason": "verified reason"} for identity in ids]
    wrong = {
        "missing": good[:1],
        "duplicate": [good[0], good[0], good[2]],
        "unknown": [*good[:2], {"contentId": "invented", "reason": "wrong"}],
        "blank": [{"contentId": identity, "reason": "  "} for identity in ids],
        "null": None,
        "blank_reply": good,
    }[invalid]
    calls = []

    def transport(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(503)
        value = {
            "replyText": "  " if invalid == "blank_reply" and len(calls) == 2 else "answer",
            "recommendations": wrong if len(calls) == 2 else good,
        }
        return httpx.Response(
            200, json={"candidates": [{"content": {"parts": [{"text": json.dumps(value)}]}}]}
        )

    ai_app.state.ai_transport = httpx.MockTransport(transport)
    result = asyncio.run(
        generate(
            ai_app,
            "answer",
            {"mode": "RAG", "cards": [{"content": {"contentId": x}} for x in ids]},
            Answer,
            datetime.now(timezone.utc) + timedelta(seconds=15),
        )
    )
    assert len(calls) == result["execution"]["attempts"] == 3
    assert result["recommendations"] == good


@pytest.mark.parametrize("attempts", [3, 4])
def test_answer_missing_items_exhausts_configured_budget(ai_app, monkeypatch, attempts):
    monkeypatch.setenv("AI_MAX_ATTEMPTS", str(attempts))
    get_settings.cache_clear()
    calls = []

    def transport(request):
        calls.append(request)
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [{"text": json.dumps({"replyText": "partial", "recommendations": []})}]
                        }
                    }
                ]
            },
        )

    ai_app.state.ai_transport = httpx.MockTransport(transport)
    with pytest.raises(DomainError) as error:
        asyncio.run(
            generate(
                ai_app,
                "answer",
                {"mode": "RAG", "cards": [{"content": {"contentId": "expected"}}]},
                Answer,
                datetime.now(timezone.utc) + timedelta(seconds=15),
            )
        )
    assert error.value.code == "AI_UPSTREAM_ERROR"
    assert len(calls) == attempts


def test_chat_answer_rejects_nonempty_recommendations(ai_app):
    calls = []

    def transport(request):
        calls.append(request)
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": json.dumps(
                                        {
                                            "replyText": "hello",
                                            "recommendations": [{"contentId": "invented", "reason": "wrong"}]
                                            if len(calls) == 1
                                            else None,
                                        }
                                    )
                                }
                            ]
                        }
                    }
                ]
            },
        )

    ai_app.state.ai_transport = httpx.MockTransport(transport)
    value = asyncio.run(
        generate(
            ai_app,
            "answer",
            {"mode": "CHAT", "cards": None},
            Answer,
            datetime.now(timezone.utc) + timedelta(seconds=15),
        )
    )
    assert value["recommendations"] is None
    assert len(calls) == 2


def test_invalid_answer_does_not_reset_deadline(ai_app, monkeypatch):
    import app.adapters.ai as adapter

    start = datetime.now(timezone.utc)
    deadline = start + timedelta(seconds=15)
    clock = [start]
    calls = []

    class Clock:
        @staticmethod
        def now(tz):
            return clock[0]

    def transport(request):
        calls.append(request)
        clock[0] = deadline + timedelta(seconds=1)
        value = {"replyText": "partial", "recommendations": []}
        return httpx.Response(
            200, json={"candidates": [{"content": {"parts": [{"text": json.dumps(value)}]}}]}
        )

    monkeypatch.setattr(adapter, "datetime", Clock)
    ai_app.state.ai_transport = httpx.MockTransport(transport)
    with pytest.raises(DomainError) as error:
        asyncio.run(
            generate(ai_app, "answer", {"cards": [{"content": {"contentId": "expected"}}]}, Answer, deadline)
        )
    assert error.value.code == "AI_TIMEOUT"
    assert len(calls) == 1


@pytest.mark.parametrize("recommendations", [None, [], "omitted"])
def test_chat_empty_recommendations_normalize_without_retry(ai_app, recommendations):
    calls = []

    def transport(request):
        calls.append(request)
        value = {"replyText": "안녕하세요", "recommendations": recommendations}
        if recommendations == "omitted":
            del value["recommendations"]
        return httpx.Response(
            200, json={"candidates": [{"content": {"parts": [{"text": json.dumps(value)}]}}]}
        )

    ai_app.state.ai_transport = httpx.MockTransport(transport)
    value = asyncio.run(
        generate(
            ai_app,
            "answer",
            {"mode": "CHAT", "cards": None},
            Answer,
            datetime.now(timezone.utc) + timedelta(seconds=15),
        )
    )
    assert value["recommendations"] is None
    assert value["execution"]["attempts"] == len(calls) == 1


def test_rag_missing_recommendations_remains_an_error(ai_app):
    calls = []

    def transport(request):
        calls.append(request)
        value = {"replyText": "missing"}
        return httpx.Response(
            200, json={"candidates": [{"content": {"parts": [{"text": json.dumps(value)}]}}]}
        )

    ai_app.state.ai_transport = httpx.MockTransport(transport)
    with pytest.raises(DomainError) as error:
        asyncio.run(
            generate(
                ai_app,
                "answer",
                {"mode": "RAG", "cards": []},
                Answer,
                datetime.now(timezone.utc) + timedelta(seconds=15),
            )
        )
    assert error.value.code == "AI_UPSTREAM_ERROR"
    assert len(calls) == 3
