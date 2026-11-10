import asyncio
from contextlib import asynccontextmanager

from app import llm_metrics


def test_usage_rejects_invalid_provider_values():
    usage = {"input": 0, "output": 0, "total": 0}
    for value in [None, [], {"promptTokenCount": True, "candidatesTokenCount": -1, "totalTokenCount": "5"}]:
        llm_metrics.add_usage(usage, value)
    assert usage == {"input": 0, "output": 0, "total": 0}


def test_metrics_storage_failure_does_not_break_ai(monkeypatch, caplog):
    @asynccontextmanager
    async def broken():
        raise ConnectionError("private DSN must not be logged")
        yield

    monkeypatch.setenv("DATABASE_URL", "synthetic-config-only")
    llm_metrics.get_settings.cache_clear()
    monkeypatch.setattr(llm_metrics, "database", broken)
    try:
        asyncio.run(llm_metrics.record_call("answer", "success", 1, {"input": 0, "output": 0, "total": 0}))
        assert "LLM metrics write unavailable" in caplog.text
        assert "private" not in caplog.text
    finally:
        llm_metrics.get_settings.cache_clear()
