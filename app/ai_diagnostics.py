"""Bounded AI diagnostics: identifiers and schema labels only, never provider values."""

import json
import logging

from pydantic import ValidationError

from app.tracing import current_chat_request_id

logger = logging.getLogger("app.ai")

FIELD_TYPES = {
    "intent": "enum(CHAT,RAG)",
    "query": "string",
    "conditions": "object",
    "conditions.genreIds": "array",
    "conditions.situationIds": "array",
    "conditions.moodIds": "array",
    "conditions.minRuntimeMinutes": "integer",
    "conditions.maxRuntimeMinutes": "integer",
    "conditions.excludeWatched": "boolean",
}
ERROR_TYPES = frozenset(
    {
        "bool_type",
        "int_type",
        "int_parsing",
        "string_type",
        "list_type",
        "dict_type",
        "model_type",
        "literal_error",
        "missing",
        "json_invalid",
        "extra_forbidden",
        "value_error",
        "greater_than_equal",
        "less_than_equal",
        "string_too_short",
        "string_too_long",
    }
)


def configure_ai_logging() -> None:
    logger.setLevel(logging.INFO)
    if not any(handler.name == "chat-ai-diagnostics" for handler in logger.handlers):
        handler = logging.StreamHandler()
        handler.name = "chat-ai-diagnostics"
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)


def json_type(value: object) -> str:
    if value is None:
        return "null"
    return {
        bool: "boolean",
        int: "integer",
        float: "number",
        str: "string",
        list: "array",
        dict: "object",
    }.get(type(value), "unknown")


def validation_details(error: ValidationError) -> list[dict[str, str]]:
    fields = {part for field in FIELD_TYPES for part in field.split(".")}
    details = []
    for item in error.errors(include_url=False, include_context=False)[:8]:
        parts = [
            str(part) if part in fields else "item" if isinstance(part, int) else "unknown_field"
            for part in item["loc"]
        ]
        field = ".".join(parts) or "$"
        expected = FIELD_TYPES.get(field, "string" if parts and parts[-1] == "item" else "absent")
        if field == "$":
            expected = "object"
        code = item["type"] if item["type"] in ERROR_TYPES else "validation_error"
        details.append(
            {
                "field": field,
                "errorType": code,
                "expectedType": expected,
                "actualType": "missing" if code == "missing" else json_type(item.get("input")),
            }
        )
    return details


def log_attempt(
    trace: str,
    stage: str,
    model: str,
    version: str,
    attempt: int,
    status: int | None,
    outcome: str,
    errors: list[dict[str, str]] | None = None,
) -> None:
    logger.info(
        json.dumps(
            {
                "event": "ai_attempt",
                "requestId": trace,
                "chatRequestId": current_chat_request_id.get(),
                "stage": stage,
                "model": model,
                "promptVersion": version,
                "attempt": attempt,
                "httpStatus": status,
                "outcome": outcome,
                "validationErrors": errors or [],
            },
            ensure_ascii=True,
        )
    )
