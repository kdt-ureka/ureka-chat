"""Gemini REST adapter. HTTPX has no automatic retries; attempts are counted here."""

import asyncio
import json
import logging
from contextlib import AsyncExitStack
from datetime import datetime, timezone
from pathlib import Path

import httpx
from fastapi import FastAPI
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app import llm_metrics
from app.ai_diagnostics import log_attempt, validation_details
from app.config import get_settings
from app.errors import DomainError
from app.tracing import request_id
from app.types import JsonObject

logger = logging.getLogger(__name__)


class PersonaProfile(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: str = Field(min_length=1, max_length=20)
    description: str = Field(min_length=1)
    personaInstructions: str = Field(min_length=1)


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
    if stage != "persona" or schema is not PersonaProfile:
        raise DomainError(503, "AI_UNAVAILABLE", "Unsupported AI stage")
    generation_config["responseJsonSchema"] = PersonaProfile.model_json_schema()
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
                if any(not value[key].strip() for key in ("name", "description", "personaInstructions")):
                    raise ValueError("Blank persona profile")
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
                errors = validation_details(exc) if isinstance(exc, ValidationError) else []
                log_attempt(trace, stage, model, version, attempt, status, "validation_error", errors)
                retry_correction = {
                    "outputCorrection": "Return the complete persona profile matching responseJsonSchema. "
                    "Use nonblank name, description and personaInstructions without commentary.",
                    "validationErrors": errors,
                }
                last = DomainError(502, "AI_UPSTREAM_ERROR", "")
        remaining(deadline)
        raise last


async def _record_generation(stage: str, outcome: str, stats: dict, deadline: datetime) -> None:
    budget = min(0.25, max(0, (deadline - datetime.now(timezone.utc)).total_seconds()))
    if budget > 0:
        try:
            async with asyncio.timeout(budget):
                await llm_metrics.record_call(stage, outcome, stats["attempts"], stats["usage"])
        except TimeoutError:
            logger.warning("LLM metrics deadline exceeded")


async def generate(
    app: FastAPI,
    stage: str,
    data: JsonObject,
    schema: type[BaseModel],
    deadline: datetime,
    *,
    deferred_metrics: AsyncExitStack | None = None,
) -> JsonObject:
    stats = {"attempts": 0, "usage": {"input": 0, "output": 0, "total": 0}}
    outcome = "failure"
    try:
        result = await _generate(app, stage, data, schema, deadline, stats)
        outcome = "success"
        return result
    finally:
        if deferred_metrics is None:
            await _record_generation(stage, outcome, stats, deadline)
        else:
            deferred_metrics.push_async_callback(_record_generation, stage, outcome, stats, deadline)
