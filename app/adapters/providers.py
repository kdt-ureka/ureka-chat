import httpx
from fastapi import FastAPI

from app.config import get_settings
from app.errors import MESSAGES, DomainError
from app.schemas.chat import ChatInput, GenreInput
from app.schemas.personas import Preferences
from app.tracing import request_id
from app.types import JsonObject, ProviderInput

RECOMMEND_INPUT_CODES = frozenset(
    {
        "COMMON_INVALID_INPUT",
        "INVALID_SEARCH_INPUT",
        "UNKNOWN_OR_INACTIVE_OPTION",
        "NO_ACTIVE_SELECTED_PROVIDER",
    }
)


async def call_provider(
    app: FastAPI,
    service: str,
    method: str,
    path: str,
    *,
    body: JsonObject | ProviderInput | None = None,
    params: list[tuple[str, str]] | None = None,
    timeout: float = 8.0,
    allow_no_content: bool = False,
) -> JsonObject:
    settings = get_settings()
    if not settings.internal_service_token:
        raise DomainError(503, "COMMON_SERVICE_UNAVAILABLE", "서비스 연결을 준비 중입니다")
    base = {
        "content": settings.content_base_url,
        "recommend": settings.recommend_base_url,
        "agent": settings.agent_base_url,
    }[service]
    try:
        async with httpx.AsyncClient(
            base_url=base,
            transport=getattr(app.state, "provider_transport", None),
            timeout=timeout,
            headers={
                "X-Internal-Token": settings.internal_service_token,
                "X-Request-Id": (body or {}).get("requestId", request_id()),
            },
        ) as client:
            response = await client.request(method, path, json=body, params=params)
            if response.status_code == 404 and service == "content" and "/watch-links/" in path:
                raise DomainError(404, "COMMON_NOT_FOUND", "찾을 수 없습니다")
            response.raise_for_status()
            if allow_no_content and response.status_code == 204:
                return {}
            data = response.json()
            if not isinstance(data, dict):
                raise ValueError("invalid response")
            return data
    except DomainError:
        raise
    except httpx.TimeoutException:
        code = "AI_TIMEOUT" if service == "recommend" else "COMMON_SERVICE_UNAVAILABLE"
        raise DomainError(
            504 if service == "recommend" else 503, code, "응답 시간이 초과되었습니다"
        ) from None
    except httpx.HTTPStatusError as exc:
        if service == "recommend" and exc.response.status_code == 400:
            try:
                payload = exc.response.json()
            except (ValueError, RecursionError):
                payload = None
            error = payload.get("error") if isinstance(payload, dict) else None
            code = error.get("code") if isinstance(error, dict) else None
            if isinstance(code, str) and code in RECOMMEND_INPUT_CODES:
                raise DomainError(400, code, MESSAGES[code]) from None
        if service == "recommend" and exc.response.status_code == 504:
            raise DomainError(504, "AI_TIMEOUT", MESSAGES["AI_TIMEOUT"]) from None
        code = "AI_UNAVAILABLE" if service == "recommend" else "COMMON_SERVICE_UNAVAILABLE"
        status = 503
        if service == "recommend" and exc.response.status_code not in {429, 503}:
            code, status = "AI_UPSTREAM_ERROR", 502
        raise DomainError(status, code, "서비스 요청에 실패했습니다") from None
    except httpx.HTTPError:
        code = "AI_UNAVAILABLE" if service == "recommend" else "COMMON_SERVICE_UNAVAILABLE"
        raise DomainError(503, code, "서비스 요청에 실패했습니다") from None
    except (ValueError, TypeError):
        code = "AI_UPSTREAM_ERROR" if service == "recommend" else "COMMON_SERVICE_UNAVAILABLE"
        raise DomainError(502 if service == "recommend" else 503, code, "잘못된 서비스 응답입니다") from None


async def validate_preferences(app: FastAPI, preferences: Preferences | GenreInput) -> dict:
    result = await call_provider(app, "content", "GET", "/api/content/v1/catalogs")
    try:
        catalogs = result["data"]
        available = {x["contentTypeId"] for x in catalogs["contentTypes"] if x["available"]}
        genres = {x["id"] for x in catalogs["genres"] if x["contentTypeId"] in available}
        otts = {x["ottProviderId"] for x in catalogs["otts"]}
        eras = {x["id"] for x in catalogs["eras"]}
        if isinstance(preferences, Preferences) and preferences.countryCodes:
            countries = catalogs["countries"]
            if not isinstance(countries, list):
                raise TypeError("Invalid country catalog")
            country_codes = {item["code"] for item in countries}
            if not set(preferences.countryCodes) <= country_codes:
                raise DomainError(400, "COMMON_INVALID_INPUT", "선호 국가를 확인해 주세요")
        if (
            not set(preferences.genreIds) <= genres
            or not set(getattr(preferences, "ottProviderIds", [])) <= otts
            or not set(getattr(preferences, "eraIds", [])) <= eras
        ):
            raise DomainError(400, "COMMON_INVALID_INPUT", "선택 항목을 확인해 주세요")
    except (KeyError, TypeError):
        raise DomainError(503, "COMMON_SERVICE_UNAVAILABLE", "선택 목록을 불러올 수 없습니다") from None

    return catalogs


async def validate_conditions(app: FastAPI, body: GenreInput | ChatInput) -> None:
    merged = {
        **body.conditions.model_dump(exclude_unset=True),
        **body.finalOverrides.model_dump(exclude_unset=True),
    }
    selected = {"genreIds": "genres", "situationIds": "situations", "moodIds": "moods"}
    if any(merged.get(field) for field in selected):
        response = await call_provider(app, "content", "GET", "/api/content/v1/catalogs")
        try:
            catalogs = response["data"]
            available = {x["contentTypeId"] for x in catalogs["contentTypes"] if x["available"]}
            for field, collection in selected.items():
                options = catalogs[collection]
                valid = {
                    x["id"] for x in options if collection != "genres" or x["contentTypeId"] in available
                }
                if not set(merged.get(field, [])) <= valid:
                    raise DomainError(400, "COMMON_INVALID_INPUT", "선택 조건을 확인해 주세요")
        except (KeyError, TypeError):
            raise DomainError(503, "COMMON_SERVICE_UNAVAILABLE", "선택 목록을 불러올 수 없습니다") from None
    minimum, maximum = merged.get("minRuntimeMinutes"), merged.get("maxRuntimeMinutes")
    if minimum is not None and maximum is not None and minimum > maximum:
        raise DomainError(400, "COMMON_INVALID_INPUT", "러닝타임 범위를 확인해 주세요")


async def effective_ott_ids(app: FastAPI, selected: list[str]) -> list[str]:
    if not selected:
        return []
    response = await call_provider(app, "content", "GET", "/api/content/v1/catalogs")
    try:
        valid = supported_ott_ids(response["data"])
        return [x for x in selected if x in valid]
    except (KeyError, TypeError, AttributeError):
        raise DomainError(503, "COMMON_SERVICE_UNAVAILABLE", "선택 목록을 불러올 수 없습니다") from None


def supported_ott_ids(catalogs: dict) -> set[str]:
    supported = {
        "넷플릭스",
        "티빙",
        "왓챠",
        "웨이브",
        "디즈니+",
        "netflix",
        "tving",
        "watcha",
        "wavve",
        "disney+",
    }
    try:
        return {x["ottProviderId"] for x in catalogs["otts"] if x["label"].strip().casefold() in supported}
    except (KeyError, TypeError, AttributeError):
        raise DomainError(503, "COMMON_SERVICE_UNAVAILABLE", "선택 목록을 불러올 수 없습니다") from None
