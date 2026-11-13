from contextvars import ContextVar

from app.ids import new_id

current_request_id: ContextVar[str | None] = ContextVar("request_id", default=None)
current_chat_request_id: ContextVar[str | None] = ContextVar("chat_request_id", default=None)


def request_id() -> str:
    return current_request_id.get() or new_id()
