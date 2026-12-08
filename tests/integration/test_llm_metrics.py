import asyncio

import psycopg

from app.config import get_settings
from app.llm_metrics import record_call


def test_llm_counters_are_shared_and_exposed_without_private_labels(api):
    client, _, _, url = api
    with psycopg.connect(url) as conn:
        conn.execute("TRUNCATE chat.llm_metrics")
    # Separate event loops/connections stand in for API and worker processes.
    asyncio.run(record_call("answer", "success", 2, {"input": 10, "output": 3, "total": 15}))
    asyncio.run(record_call("answer", "success", 1, {"input": 4, "output": 2, "total": 6}))
    asyncio.run(record_call("interpret", "failure", 3, {"input": 0, "output": 0, "total": 0}))
    assert client.get("/internal/v1/metrics").status_code == 401
    response = client.get("/internal/v1/metrics", headers={"Authorization": "Bearer metrics-test-token"})
    assert response.status_code == 200
    assert 'ohp_llm_calls_total{stage="answer",outcome="success"} 2' in response.text
    assert 'ohp_llm_attempts_total{stage="answer",outcome="success"} 3' in response.text
    assert 'ohp_llm_tokens_total{stage="answer",outcome="success",type="input"} 14' in response.text
    assert 'ohp_llm_tokens_total{stage="answer",outcome="success",type="total"} 21' in response.text
    assert 'ohp_llm_attempts_total{stage="interpret",outcome="failure"} 3' in response.text
    assert "actor_id" not in response.text and "request_id" not in response.text


def test_metrics_credentials_are_isolated(api, monkeypatch):
    client, _, _, _ = api
    metrics = "/internal/v1/metrics"
    bearer = {"Authorization": "Bearer metrics-test-token"}
    for headers in (
        {"X-Internal-Token": "local-test-token"},
        {"Authorization": "Bearer local-test-token"},
        {"Authorization": "Basic metrics-test-token"},
    ):
        assert client.get(metrics, headers=headers).status_code == 401

    eligibility = "/internal/v1/actors/00000000-0000-4000-8000-000000000001/contents/00000000-0000-4000-8000-000000000002/rating-eligibility"
    assert client.get(eligibility, headers=bearer).status_code == 401
    assert client.get(eligibility, headers={"X-Internal-Token": "metrics-test-token"}).status_code == 401

    monkeypatch.setenv("CHAT_METRICS_TOKEN", "")
    get_settings.cache_clear()
    assert client.get(metrics, headers=bearer).status_code == 401
