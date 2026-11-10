from typing import TypedDict


class FieldIssue(TypedDict):
    field: str
    reason: str


MESSAGES = {
    "INVALID_SEARCH_INPUT": "검색 입력값을 확인해 주세요",
    "UNKNOWN_OR_INACTIVE_OPTION": "검색 조건을 다시 선택해 주세요",
    "NO_ACTIVE_SELECTED_PROVIDER": "이용 가능한 OTT를 다시 선택해 주세요",
    "COMMON_INVALID_INPUT": "입력값을 확인해 주세요",
    "COMMON_INVALID_CURSOR": "잘못된 커서입니다",
    "AUTH_UNAUTHORIZED": "로그인이 필요합니다",
    "AUTH_TOKEN_EXPIRED": "토큰이 만료되었습니다",
    "AUTH_FORBIDDEN": "권한이 없습니다",
    "COMMON_NOT_FOUND": "찾을 수 없습니다",
    "INTERNAL_ERROR": "일시적인 오류가 발생했습니다",
    "AI_UPSTREAM_ERROR": "AI 응답을 처리하지 못했습니다",
    "AI_UNAVAILABLE": "AI 서비스를 일시적으로 사용할 수 없습니다",
    "AI_TIMEOUT": "AI 응답이 지연되고 있습니다",
    "COMMON_SERVICE_UNAVAILABLE": "일시적으로 사용할 수 없습니다",
    "COMMON_METHOD_NOT_ALLOWED": "지원하지 않는 요청입니다.",
    "COMMON_IDEMPOTENCY_CONFLICT": "같은 요청 키에 다른 내용이 전달되었습니다.",
}


class DomainError(Exception):
    def __init__(self, status: int, code: str, message: str, details: list[FieldIssue] | None = None) -> None:
        self.status, self.code = status, code
        self.message = MESSAGES.get(code, message)
        self.details = details or []
        super().__init__(code)


def invalid(message: str = "입력값을 확인해 주세요") -> DomainError:
    return DomainError(400, "COMMON_INVALID_INPUT", message)


def not_found() -> DomainError:
    return DomainError(404, "COMMON_NOT_FOUND", "찾을 수 없습니다")
