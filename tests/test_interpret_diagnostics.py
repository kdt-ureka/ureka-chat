import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app.adapters.ai import Interpretation, generate
from app.config import get_settings
from app.errors import DomainError
from app.tracing import current_request_id
from tests.test_ai_adapter import ai_app as ai_app


def response(value):
    return httpx.Response(
        200,
        json={"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": json.dumps(value)}]}}]},
    )


def run(app, data=None):
    return asyncio.run(
        generate(
            app, "interpret", data or {}, Interpretation, datetime.now(timezone.utc) + timedelta(seconds=15)
        )
    )


def test_interpret_provider_gets_schema(ai_app):
    requests = []

    def transport(request):
        requests.append(json.loads(request.content))
        return response({"intent": "CHAT", "query": "", "conditions": {}})

    ai_app.state.ai_transport = httpx.MockTransport(transport)
    run(ai_app)
    schema = requests[0]["generationConfig"]["responseJsonSchema"]
    assert schema["properties"]["intent"]["enum"] == ["CHAT", "RAG"]
    conditions = schema["$defs"]["Conditions"]
    assert conditions["properties"]["excludeWatched"]["type"] == "boolean"
    assert conditions["properties"]["genreIds"]["type"] == "array"
    assert conditions["properties"]["minRuntimeMinutes"]["type"] == "integer"
    assert conditions["properties"]["minRuntimeMinutes"]["minimum"] == 0
    assert conditions["additionalProperties"] is False
    assert "conditions" in schema["required"]


def test_interpret_corrects_wrong_type_and_logs_safe_metadata(ai_app, monkeypatch, caplog):
    monkeypatch.setenv("AI_API_KEY", "private-key-never-log")
    get_settings.cache_clear()
    caplog.set_level(logging.INFO)
    requests = []

    def transport(request):
        data = json.loads(request.content)
        requests.append(data)
        if len(requests) == 2:
            return httpx.Response(503)
        return response(
            {
                "intent": "RAG",
                "query": "private-output-text",
                "conditions": {
                    "excludeWatched": [] if len(requests) == 1 else False,
                },
            }
        )

    ai_app.state.ai_transport = httpx.MockTransport(transport)
    token = current_request_id.set("http-trace-test")
    try:
        value = run(ai_app, {"text": "private-user-text", "actorId": "private-actor"})
    finally:
        current_request_id.reset(token)
    correction = json.loads(requests[1]["contents"][0]["parts"][0]["text"])
    assert correction["validationErrors"] == [
        {
            "field": "conditions.excludeWatched",
            "errorType": "bool_type",
            "expectedType": "boolean",
            "actualType": "array",
        }
    ]
    assert value["conditions"]["excludeWatched"] is False
    assert value["execution"]["attempts"] == len(requests) == 3
    records = [json.loads(record.message) for record in caplog.records if record.message.startswith("{")]
    assert len(records) == 3
    assert all(r["requestId"] == "http-trace-test" and r["stage"] == "interpret" for r in records)
    assert [r["outcome"] for r in records] == ["validation_error", "http_error", "success"]
    assert records[0]["validationErrors"] == correction["validationErrors"]
    for private in ["private-key-never-log", "private-user-text", "private-output-text", "private-actor"]:
        assert private not in caplog.text


@pytest.mark.parametrize("attempts", [3, 4])
def test_interpret_repeated_invalid_response_stops(ai_app, monkeypatch, attempts):
    monkeypatch.setenv("AI_MAX_ATTEMPTS", str(attempts))
    get_settings.cache_clear()
    calls = []

    def transport(request):
        calls.append(request)
        return response({"intent": "RAG", "query": "x", "conditions": {"excludeWatched": []}})

    ai_app.state.ai_transport = httpx.MockTransport(transport)
    with pytest.raises(DomainError) as error:
        run(ai_app)
    assert error.value.code == "AI_UPSTREAM_ERROR"
    assert len(calls) == attempts


def test_unknown_validation_field_does_not_leak_into_log_or_correction(ai_app, caplog):
    caplog.set_level(logging.INFO)
    requests = []

    def transport(request):
        requests.append(json.loads(request.content))
        return response(
            {"intent": "CHAT", "query": "", "conditions": {"private-field-name": "private-field-value"}}
        )

    ai_app.state.ai_transport = httpx.MockTransport(transport)
    with pytest.raises(DomainError):
        run(ai_app)
    retry_data = json.loads(requests[1]["contents"][0]["parts"][0]["text"])
    assert retry_data["validationErrors"][0]["field"] == "conditions.unknown_field"
    for private in ["private-field-name", "private-field-value"]:
        assert private not in caplog.text
        assert private not in json.dumps(retry_data)


def test_invalid_json_receives_safe_correction(ai_app):
    requests = []

    def transport(request):
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            return httpx.Response(
                200, json={"candidates": [{"content": {"parts": [{"text": "private broken json"}]}}]}
            )
        return response({"intent": "CHAT", "query": "", "conditions": {}})

    ai_app.state.ai_transport = httpx.MockTransport(transport)
    assert run(ai_app)["execution"]["attempts"] == 2
    errors = json.loads(requests[1]["contents"][0]["parts"][0]["text"])["validationErrors"]
    assert errors[0]["errorType"] == "json_invalid"
    assert "private broken json" not in json.dumps(errors)


@pytest.mark.parametrize(
    "failure,code,outcome,attempts",
    [
        ("permanent", "AI_UPSTREAM_ERROR", "http_error", 1),
        ("transport", "AI_UNAVAILABLE", "transport_error", 3),
        ("timeout", "AI_TIMEOUT", "timeout", 3),
        ("finish", "AI_UPSTREAM_ERROR", "finish_error", 1),
    ],
)
def test_error_diagnostics_preserve_codes_without_exception_text(
    ai_app, caplog, failure, code, outcome, attempts
):
    caplog.set_level(logging.INFO, logger="app.ai")

    def transport(request):
        if failure == "transport":
            raise httpx.ConnectError("private-exception-detail", request=request)
        if failure == "timeout":
            raise httpx.ReadTimeout("private-exception-detail", request=request)
        if failure == "permanent":
            return httpx.Response(401, text="private-provider-body")
        return httpx.Response(200, json={"candidates": [{"finishReason": "SAFETY"}]})

    ai_app.state.ai_transport = httpx.MockTransport(transport)
    with pytest.raises(DomainError) as error:
        run(ai_app)
    assert error.value.code == code
    records = [json.loads(r.message) for r in caplog.records if r.name == "app.ai"]
    assert len(records) == attempts
    assert all(record["outcome"] == outcome for record in records)
    assert "private-exception-detail" not in caplog.text
    assert "private-provider-body" not in caplog.text
