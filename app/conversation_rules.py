import re
import unicodedata

CONVERSATION_LIMIT = 10


def conversation_title(message: str) -> str:
    normalized = unicodedata.normalize("NFC", message)
    plain = "".join(" " if unicodedata.category(char) == "Cc" else char for char in normalized)
    return re.sub(r"\s+", " ", plain).strip()[:30] or "새 대화"
