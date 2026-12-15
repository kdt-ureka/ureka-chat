import re
import unicodedata
from datetime import datetime
from zoneinfo import ZoneInfo

CONVERSATION_LIMIT = 10
AUTO_TITLE_LIMIT = 30


def title_text(value: str) -> str:
    normalized = unicodedata.normalize("NFC", value)
    plain = "".join(" " if unicodedata.category(char) == "Cc" else char for char in normalized)
    return re.sub(r"\s+", " ", plain).strip()


def conversation_title(message: str) -> str:
    return title_text(message)[:AUTO_TITLE_LIMIT] or "새 대화"


def agent_conversation_title(name: str, created_at: datetime) -> str:
    local = created_at.astimezone(ZoneInfo("Asia/Seoul"))
    suffix = f" 작품 추천 ({local.month}/{local.day})"
    return title_text(name)[: AUTO_TITLE_LIMIT - len(suffix)].rstrip() + suffix
