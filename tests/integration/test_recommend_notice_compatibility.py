"""Optional round trip against the pinned Recommend checkout and its real HTTP endpoint."""

import json
import os
import subprocess
import sys

import httpx
import pytest

from app.main import app
from tests.integration.test_chat_flow import create_custom, flow, notice_flag, send_chat  # noqa: F401

# Run in a separate interpreter because both services have an app package.
RECOMMEND_HTTP = """
import json
import sys

import httpx
from fastapi.testclient import TestClient

from app.config import get_settings
from app.main import app
from tests.test_interpret import Fakes, model_output, post, real_settings

payload = json.load(sys.stdin)
query = payload["query"]
if query == "제목을 제외하고 40분 이하 TV 추천":
    output = model_output(filters={"media": "tv", "runtime_max": 40}, exclude_titles=["작품 나"])
elif query == "이 작품들은 전부 제외해 줘":
    output = model_output(exclude_titles=[f"합성 작품 {i:03d}" for i in range(99)])
elif query == "이 두 편도 제외해 줘":
    output = model_output(intent="refine", exclude_titles=["합성 작품 500", "합성 작품 501"])
else:
    output = model_output(intent="refine")

fakes = Fakes([output])
app.state.genai_transport = httpx.MockTransport(fakes.gemini)
app.state.catalog_transport = httpx.MockTransport(fakes.catalog)
app.dependency_overrides[get_settings] = lambda: real_settings(
    condition_notice_enabled=True, condition_limit_notice_enabled=query != "응"
)
response = post(TestClient(app), payload)
print(json.dumps([response.status_code, response.json()]))
"""


@pytest.mark.skipif(not os.getenv("TEST_RECOMMEND_CHECKOUT"), reason="requires pinned Recommend checkout")
@pytest.mark.parametrize("scenario", ["release", "limit"])
def test_recommend_notice_round_trip(flow, notice_flag, scenario):  # noqa: F811
    original = app.state.provider_transport
    replies = []

    def transport(request):
        if request.url.path != "/internal/v1/recommendations":
            return original.handle_request(request)
        reply = subprocess.run(
            [sys.executable, "-c", RECOMMEND_HTTP],
            input=request.content,
            capture_output=True,
            cwd=os.environ["TEST_RECOMMEND_CHECKOUT"],
            check=True,
            timeout=8,
        )
        status, body = json.loads(reply.stdout.splitlines()[-1])
        replies.append(body)
        return httpx.Response(status, json=body)

    app.state.provider_transport = httpx.MockTransport(transport)
    signature = "CHAT-RECOMMEND-NOTICE-ROUND-TRIP"
    try:
        persona = create_custom(flow)
        if scenario == "release":
            for query, code, copy in (
                (
                    "제목을 제외하고 40분 이하 TV 추천",
                    "EXCLUDE_TITLE_UNSUPPORTED",
                    "작품 제목으로 제외할 수 없어요",
                ),
                ("그 조건은 빼줘", "TV_RUNTIME_UNSUPPORTED", "TV는 러닝타임을 확인할 수 없어요"),
            ):
                _, state = send_chat(flow, persona, query)
                assert state["status"] == "COMPLETED", signature
                assert copy in state["assistantMessage"]["text"] and replies[-1]["messageCode"] == code, (
                    signature
                )
            assert "excludeTitles" not in replies[-1]["interpretation"]["filters"], signature
            assert replies[-1]["interpretation"]["filters"]["runtimeMax"] == 40, signature

            return
        for query, code, copy in (
            ("이 작품들은 전부 제외해 줘", "EXCLUDE_TITLE_UNSUPPORTED", "작품 제목으로 제외할 수 없어요"),
            ("이 두 편도 제외해 줘", "CONDITION_LIMIT_EXCEEDED", "이번 요청을 적용하지 못했어요"),
            ("응", "CONDITION_TARGET_UNSPECIFIED", "줄이거나 빼려는 조건을 구체적으로 알려 주세요"),
        ):
            _, state = send_chat(flow, persona, query)
            assert state["status"] == "COMPLETED", signature
            assert copy in state["assistantMessage"]["text"] and replies[-1]["messageCode"] == code, signature
        assert (
            replies[-1]["interpretation"] == replies[-2]["interpretation"] == replies[-3]["interpretation"]
        ), signature
    finally:
        app.state.provider_transport = original
