from datetime import datetime, timezone

import pytest

from app.conversation_rules import agent_conversation_title


@pytest.mark.parametrize(
    ("created_at", "expected"),
    [
        (datetime(2026, 1, 4, 14, 59, 59, tzinfo=timezone.utc), "김가람 작품 추천 (1/4)"),
        (datetime(2026, 1, 4, 15, 0, tzinfo=timezone.utc), "김가람 작품 추천 (1/5)"),
    ],
)
def test_agent_title_switches_date_at_korean_midnight(created_at, expected):
    assert agent_conversation_title("김가람", created_at) == expected


def test_agent_title_truncates_name_to_keep_suffix_within_thirty_code_points():
    created_at = datetime(2026, 12, 15, tzinfo=timezone.utc)
    suffix = " 작품 추천 (12/15)"
    title = agent_conversation_title("  " + "e\u0301" * 40 + "\t", created_at)
    assert len(title) == 30
    assert title == "é" * (30 - len(suffix)) + suffix
