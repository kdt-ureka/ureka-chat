"""Operational usage counters, not provider billing amounts."""

import asyncio
import logging
from collections.abc import Mapping

from sqlalchemy import text

from app.config import get_settings
from app.repositories.database import database

STAGES = frozenset({"interpret", "answer", "persona"})
TOKEN_FIELDS = {"input": "promptTokenCount", "output": "candidatesTokenCount", "total": "totalTokenCount"}
logger = logging.getLogger(__name__)


def add_usage(totals: dict[str, int], raw: object) -> None:
    if not isinstance(raw, dict):
        return
    for label, field in TOKEN_FIELDS.items():
        value = raw.get(field)
        if type(value) is int and 0 <= value <= 1_000_000_000:
            totals[label] += value


async def record_call(stage: str, outcome: str, attempts: int, usage: dict[str, int]) -> None:
    if stage not in STAGES or not get_settings().database_url:
        return
    try:
        async with asyncio.timeout(0.25):
            async with database() as conn:
                await conn.execute(
                    text("""
                    INSERT INTO chat.llm_metrics(stage, outcome, calls, attempts, input_tokens, output_tokens, total_tokens)
                    VALUES (:stage, :outcome, 1, :attempts, :input, :output, :total)
                    ON CONFLICT (stage, outcome) DO UPDATE SET
                        calls=llm_metrics.calls+1,
                        attempts=llm_metrics.attempts+EXCLUDED.attempts,
                        input_tokens=llm_metrics.input_tokens+EXCLUDED.input_tokens,
                        output_tokens=llm_metrics.output_tokens+EXCLUDED.output_tokens,
                        total_tokens=llm_metrics.total_tokens+EXCLUDED.total_tokens
                """),
                    {"stage": stage, "outcome": outcome, "attempts": attempts, **usage},
                )
    except Exception:
        logger.warning("LLM metrics write unavailable")


def render(rows: list[Mapping]) -> list[str]:
    lines = [
        "# TYPE ohp_llm_calls_total counter",
        "# TYPE ohp_llm_attempts_total counter",
        "# TYPE ohp_llm_tokens_total counter",
    ]
    for row in rows:
        stage, outcome = row["stage"], row["outcome"]
        lines.append(f'ohp_llm_calls_total{{stage="{stage}",outcome="{outcome}"}} {row["calls"]}')
        lines.append(f'ohp_llm_attempts_total{{stage="{stage}",outcome="{outcome}"}} {row["attempts"]}')
        for kind in TOKEN_FIELDS:
            lines.append(
                f'ohp_llm_tokens_total{{stage="{stage}",outcome="{outcome}",type="{kind}"}} {row[kind + "_tokens"]}'
            )
    return lines
