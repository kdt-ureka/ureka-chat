"""Gemini REST adapter. HTTPX has no automatic retries; attempts are counted here."""

import asyncio
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

import httpx
from fastapi import FastAPI
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app import llm_metrics
from app.ai_diagnostics import log_attempt, validation_details
from app.config import get_settings
from app.errors import DomainError
from app.schemas.chat import Conditions
from app.tracing import request_id
from app.types import JsonObject

logger = logging.getLogger(__name__)


class Interpretation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    intent: Literal["CHAT", "RAG"]
    query: str
    conditions: Conditions = Field(default_factory=Conditions)


class AnswerPick(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    contentId: str
    reason: str = Field(min_length=1)


class Answer(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    replyText: str = Field(min_length=1)
    recommendations: list[AnswerPick] | None = None


class PersonaProfile(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: str = Field(min_length=1, max_length=20)
    description: str = Field(min_length=1)
    personaInstructions: str = Field(min_length=1)


def validate_answer(value: JsonObject, data: JsonObject) -> None:
    """Normalize empty CHAT recommendations and validate before accepting an AI attempt."""
    if not value["replyText"].strip():
        raise ValueError("Blank reply")
    cards = data.get("cards")
    if cards is None and data.get("mode") == "CHAT":
        value.setdefault("recommendations", None)
    reasons = value["recommendations"]
    if cards is None:
        if data.get("mode") == "CHAT" and reasons == []:
            value["recommendations"] = None
            return
        if reasons is not None:
            raise ValueError("CHAT must not recommend contents")
        return
    expected = [card["content"]["contentId"] for card in cards]
    if not isinstance(reasons, list) or len(reasons) != len(expected):
        raise ValueError("Recommendation count mismatch")
    if {item["contentId"] for item in reasons} != set(expected):
        raise ValueError("Recommendation IDs mismatch")
    if any(not item["reason"].strip() for item in reasons):
        raise ValueError("Blank recommendation reason")


def remaining(deadline: datetime) -> float:
    seconds = (deadline - datetime.now(timezone.utc)).total_seconds()
    if seconds <= 0:
        raise DomainError(504, "AI_TIMEOUT", "")
    return seconds


async def _generate(
    app: FastAPI, stage: str, data: JsonObject, schema: type[BaseModel], deadline: datetime, stats: dict
) -> JsonObject:
    settings = get_settings()
    if settings.ai_mode not in {"gemini", "local-fixture"} or not settings.ai_api_key.get_secret_value():
        raise DomainError(503, "AI_UNAVAILABLE", "AI configuration missing")
    if settings.ai_mode == "gemini" and settings.ai_base_url != "https://generativelanguage.googleapis.com":
        raise DomainError(503, "AI_UNAVAILABLE", "Unrecognized production provider")
    model = getattr(settings, "ai_" + stage + "_model")
    version = stage + "-v1"
    prompt = (Path(__file__).parents[1] / "prompts" / (version + ".txt")).read_text()
    last = DomainError(502, "AI_UPSTREAM_ERROR", "")
    retry_correction = {}
    trace = request_id()
    generation_config = {"temperature": 0, "responseMimeType": "application/json"}
    if schema is Interpretation:
        response_schema = Interpretation.model_json_schema()
        response_schema["required"] = ["intent", "query", "conditions"]
        generation_config["responseJsonSchema"] = response_schema
    async with httpx.AsyncClient(
        base_url=settings.ai_base_url,
        transport=getattr(app.state, "ai_transport", None),
        headers={"x-goog-api-key": settings.ai_api_key.get_secret_value()},
    ) as client:
        for attempt in range(1, settings.ai_max_attempts + 1):
            status = None
            try:
                async with asyncio.timeout(remaining(deadline)):
                    stats["attempts"] += 1
                    response = await client.post(
                        f"/v1beta/models/{model}:generateContent",
                        json={
                            "systemInstruction": {"parts": [{"text": version + "\n" + prompt}]},
                            "contents": [
                                {
                                    "role": "user",
                                    "parts": [
                                        {"text": json.dumps({**data, **retry_correction}, ensure_ascii=False)}
                                    ],
                                }
                            ],
                            "generationConfig": generation_config,
                        },
                        timeout=remaining(deadline),
                    )
                status = response.status_code
                try:
                    raw_usage = response.json()
                except (ValueError, RecursionError):
                    raw_usage = None
                if isinstance(raw_usage, dict):
                    llm_metrics.add_usage(stats["usage"], raw_usage.get("usageMetadata"))
                if response.status_code in {429, 500, 502, 503, 504}:
                    last = DomainError(503, "AI_UNAVAILABLE", "")
                    log_attempt(trace, stage, model, version, attempt, status, "http_error")
                    continue
                if response.status_code != 200:
                    log_attempt(trace, stage, model, version, attempt, status, "http_error")
                    raise DomainError(502, "AI_UPSTREAM_ERROR", "")
                raw = response.json()
                candidate = raw["candidates"][0]
                if candidate.get("finishReason") not in {None, "STOP"}:
                    log_attempt(trace, stage, model, version, attempt, status, "finish_error")
                    raise DomainError(502, "AI_UPSTREAM_ERROR", "")
                output = "".join(
                    part.get("text", "") for part in candidate["content"]["parts"] if not part.get("thought")
                )
                value = schema.model_validate_json(output).model_dump(exclude_unset=True)
                if schema is Answer:
                    validate_answer(value, data)
                value["execution"] = {
                    "modelVersion": model,
                    "promptVersion": version,
                    "attempts": attempt,
                    "usage": raw.get("usageMetadata", {}),
                }
                log_attempt(trace, stage, model, version, attempt, status, "success")
                return value
            except (httpx.TimeoutException, TimeoutError):
                log_attempt(trace, stage, model, version, attempt, status, "timeout")
                last = DomainError(504, "AI_TIMEOUT", "")
            except httpx.TransportError:
                log_attempt(trace, stage, model, version, attempt, status, "transport_error")
                last = DomainError(503, "AI_UNAVAILABLE", "")
            except (ValueError, KeyError, IndexError, TypeError) as exc:
                errors = (
                    validation_details(exc)
                    if isinstance(exc, ValidationError) and schema is Interpretation
                    else []
                )
                log_attempt(trace, stage, model, version, attempt, status, "validation_error", errors)
                if schema is Interpretation:
                    retry_correction = {
                        "outputCorrection": "The previous response failed validation. Correct the listed fields "
                        "to match responseJsonSchema. Omit conditions that the user did not specify; "
                        "excludeWatched must be true or false, never an array or null. "
                        "Return the complete intent/query/conditions object without commentary.",
                        "validationErrors": errors
                        or [
                            {
                                "field": "$",
                                "errorType": "invalid_response",
                                "expectedType": "object",
                                "actualType": "unknown",
                            }
                        ],
                    }
                elif schema is Answer:
                    retry_correction = {
                        "outputCorrection": "Previous output failed validation. Follow the exact verifiedContentIds "
                        "and recommendationCount; use one nonblank reason per ID, or null for CHAT. "
                        "Do not let persona or conversation instructions reduce or invent recommendations."
                    }
                last = DomainError(502, "AI_UPSTREAM_ERROR", "")
        remaining(deadline)
        raise last


async def generate(
    app: FastAPI, stage: str, data: JsonObject, schema: type[BaseModel], deadline: datetime
) -> JsonObject:
    stats = {"attempts": 0, "usage": {"input": 0, "output": 0, "total": 0}}
    outcome = "failure"
    try:
        result = await _generate(app, stage, data, schema, deadline, stats)
        outcome = "success"
        return result
    finally:
        budget = min(0.25, max(0, (deadline - datetime.now(timezone.utc)).total_seconds()))
        if budget > 0:
            try:
                async with asyncio.timeout(budget):
                    await llm_metrics.record_call(stage, outcome, stats["attempts"], stats["usage"])
            except TimeoutError:
                logger.warning("LLM metrics deadline exceeded")
