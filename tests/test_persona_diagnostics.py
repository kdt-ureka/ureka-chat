import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app.adapters.ai import PersonaProfile, generate
from app.errors import DomainError
from tests.test_ai_adapter import ai_app as ai_app


def run(app):
    return asyncio.run(
        generate(app, "persona", {}, PersonaProfile, datetime.now(timezone.utc) + timedelta(seconds=15))
    )


def test_persona_schema_and_private_validation_logs(ai_app, caplog):
    caplog.set_level(logging.INFO, logger="app.ai")
    calls = []

    def transport(request):
        body = json.loads(request.content)
        calls.append(body)
        value = {"name": "Guide", "description": "synthetic", "personaInstructions": "synthetic"}
        if len(calls) == 1:
            value = {"private-field": "private-value"}
        return httpx.Response(
            200, json={"candidates": [{"content": {"parts": [{"text": json.dumps(value)}]}}]}
        )

    ai_app.state.ai_transport = httpx.MockTransport(transport)
    result = run(ai_app)
    assert result["execution"]["attempts"] == 2
    assert calls[0]["generationConfig"]["responseJsonSchema"]["additionalProperties"] is False, (
        "RAG-PERSONA-STRUCTURED"
    )
    assert "private-field" not in caplog.text and "private-value" not in caplog.text, (
        "RAG-PERSONA-PRIVATE-LOGS"
    )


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
    assert len(records) == attempts, "RAG-PERSONA-DIAGNOSTICS"
    assert all(record["outcome"] == outcome for record in records)
    assert "private-exception-detail" not in caplog.text
    assert "private-provider-body" not in caplog.text
