import re
from collections.abc import Awaitable, Callable

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from sqlalchemy.exc import OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from starlette.exceptions import HTTPException

from app.errors import DomainError
from app.ids import new_id
from app.services.paid_calls import record_rejection
from app.tracing import current_request_id


async def domain_error(request: Request, exc: DomainError) -> JSONResponse:
    await record_rejection(exc.code)
    return error_response(request, exc)


def error_response(request: Request, error: DomainError) -> JSONResponse:
    return JSONResponse(
        {
            "error": {"code": error.code, "message": error.message, "details": error.details},
            "meta": {"requestId": getattr(request.state, "request_id", new_id())},
        },
        status_code=error.status,
    )


async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    if any(x["loc"][0] == "path" for x in exc.errors()):
        return error_response(request, DomainError(404, "COMMON_NOT_FOUND", "찾을 수 없습니다"))
    details = [
        {"field": ".".join(str(part) for part in x["loc"][1:]), "reason": "입력값을 확인해 주세요"}
        for x in exc.errors()
    ]
    return error_response(
        request, DomainError(400, "COMMON_INVALID_INPUT", "입력값을 확인해 주세요", details)
    )


async def http_error(request: Request, exc: HTTPException) -> JSONResponse:
    code = {
        404: "COMMON_NOT_FOUND",
        405: "COMMON_METHOD_NOT_ALLOWED",
        401: "AUTH_UNAUTHORIZED",
        403: "AUTH_FORBIDDEN",
    }.get(exc.status_code, "INTERNAL_ERROR")
    response = error_response(request, DomainError(exc.status_code, code, "요청을 처리하지 못했습니다"))
    if exc.headers and "Allow" in exc.headers:
        response.headers["Allow"] = exc.headers["Allow"]
    return response


async def unexpected_error(request: Request, exc: Exception | None) -> JSONResponse:
    if isinstance(exc, (ConnectionError, OperationalError, PoolTimeoutError)):
        return error_response(
            request, DomainError(503, "COMMON_SERVICE_UNAVAILABLE", "일시적으로 사용할 수 없습니다")
        )
    return error_response(request, DomainError(500, "INTERNAL_ERROR", "일시적인 오류가 발생했습니다"))


def register_errors(app: FastAPI) -> None:
    app.add_exception_handler(DomainError, domain_error)
    app.add_exception_handler(RequestValidationError, validation_error)
    app.add_exception_handler(HTTPException, http_error)
    app.add_exception_handler(Exception, unexpected_error)

    @app.middleware("http")
    async def request_id(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        supplied = request.headers.get("X-Request-Id", "")
        request.state.request_id = supplied if re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", supplied) else new_id()
        token = current_request_id.set(request.state.request_id)
        try:
            try:
                response = await call_next(request)
            except Exception as exc:
                response = await unexpected_error(request, exc)
            response.headers["X-Request-Id"] = request.state.request_id
            return response
        finally:
            current_request_id.reset(token)
