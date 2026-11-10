import asyncio

import httpx
import pytest
from fastapi import FastAPI

from app.adapters.providers import call_provider
from app.config import get_settings
from app.errors import DomainError


@pytest.mark.parametrize(
    "code",
    [
        "COMMON_INVALID_INPUT",
        "INVALID_SEARCH_INPUT",
        "UNKNOWN_OR_INACTIVE_OPTION",
        "NO_ACTIVE_SELECTED_PROVIDER",
    ],
)
def test_recommend_input_errors_keep_status_and_code(monkeypatch, code):
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", "test-only")
    get_settings.cache_clear()
    app = FastAPI()
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(
            400,
            json={"error": {"code": code, "message": "secret-diagnostic", "details": [{"field": "secret"}]}},
        )

    app.state.provider_transport = httpx.MockTransport(respond)
    try:
        with pytest.raises(DomainError) as error:
            asyncio.run(call_provider(app, "recommend", "POST", "/internal/v1/recommendations"))
        assert (error.value.status, error.value.code) == (400, code)
        assert "secret" not in error.value.message
        assert error.value.details == []
        assert len(calls) == 1
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize(
    "service,status,payload,expected_status,expected_code",
    [
        ("recommend", 400, {"error": {"code": "UNTRUSTED_CODE"}}, 502, "AI_UPSTREAM_ERROR"),
        ("recommend", 400, {"error": {"code": ["INVALID_SEARCH_INPUT"]}}, 502, "AI_UPSTREAM_ERROR"),
        ("recommend", 400, {"error": []}, 502, "AI_UPSTREAM_ERROR"),
        ("recommend", 400, [], 502, "AI_UPSTREAM_ERROR"),
        ("recommend", 400, None, 502, "AI_UPSTREAM_ERROR"),
        ("recommend", 503, {"error": {"code": "INVALID_SEARCH_INPUT"}}, 503, "AI_UNAVAILABLE"),
        ("recommend", 429, {}, 503, "AI_UNAVAILABLE"),
        ("recommend", 502, {}, 502, "AI_UPSTREAM_ERROR"),
        ("content", 400, {"error": {"code": "INVALID_SEARCH_INPUT"}}, 503, "COMMON_SERVICE_UNAVAILABLE"),
    ],
)
def test_other_provider_errors_keep_existing_mapping(
    monkeypatch, service, status, payload, expected_status, expected_code
):
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", "test-only")
    get_settings.cache_clear()
    app = FastAPI()
    app.state.provider_transport = httpx.MockTransport(lambda request: httpx.Response(status, json=payload))
    try:
        with pytest.raises(DomainError) as error:
            asyncio.run(call_provider(app, service, "POST", "/internal/test"))
        assert (error.value.status, error.value.code) == (expected_status, expected_code)
    finally:
        get_settings.cache_clear()
