import asyncio
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi import FastAPI

from app.adapters.ai import PersonaProfile, generate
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
            generate(
                ai_app, "persona", {}, PersonaProfile, datetime.now(timezone.utc) + timedelta(seconds=15)
            )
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
                            "parts": [
                                {
                                    "text": json.dumps(
                                        {
                                            "name": "Guide",
                                            "description": "synthetic",
                                            "personaInstructions": "synthetic",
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
    if status == 200:
        result = asyncio.run(
            generate(
                ai_app, "persona", {}, PersonaProfile, datetime.now(timezone.utc) + timedelta(seconds=15)
            )
        )
        assert result["execution"]["attempts"] == 1
    else:
        with pytest.raises(DomainError):
            asyncio.run(
                generate(
                    ai_app, "persona", {}, PersonaProfile, datetime.now(timezone.utc) + timedelta(seconds=15)
                )
            )
    assert len(calls) == count


def test_ai_expired_deadline_makes_no_request(ai_app):
    calls = []
    ai_app.state.ai_transport = httpx.MockTransport(lambda r: calls.append(r))
    with pytest.raises(DomainError) as error:
        asyncio.run(
            generate(ai_app, "persona", {}, PersonaProfile, datetime.now(timezone.utc) - timedelta(seconds=1))
        )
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
                            "parts": [
                                {
                                    "text": json.dumps(
                                        {
                                            "name": "Guide",
                                            "description": "synthetic",
                                            "personaInstructions": "synthetic",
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
    result = asyncio.run(
        generate(ai_app, "persona", {}, PersonaProfile, datetime.now(timezone.utc) + timedelta(seconds=15))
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
            generate(
                ai_app, "persona", {}, PersonaProfile, datetime.now(timezone.utc) + timedelta(milliseconds=20)
            )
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
                            "parts": [
                                {
                                    "text": json.dumps(
                                        {
                                            "name": "Guide",
                                            "description": "synthetic",
                                            "personaInstructions": "synthetic",
                                        }
                                    )
                                }
                            ]
                        }
                    }
                ],
                "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 3, "totalTokenCount": 15},
            },
        )

    ai_app.state.ai_transport = httpx.MockTransport(transport)
    asyncio.run(
        generate(ai_app, "persona", {}, PersonaProfile, datetime.now(timezone.utc) + timedelta(seconds=15))
    )
    assert recorded == [("persona", "success", 2, {"input": 10, "output": 3, "total": 15})]
