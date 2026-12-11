import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from typing import Annotated

from fastapi import Depends, FastAPI, Request
from fastapi.openapi.utils import get_openapi
from starlette.responses import Response

from app.api.errors import error_response
from app.errors import DomainError
from app.repositories.database import database_pool
from app.types import JsonObject

from .api.chat_routes import router as chat_router
from .api.errors import register_errors
from .api.health import router as health_router
from .api.routes import internal, router
from .config import Settings, get_settings
from .observability import install_observability
from .sqs import Queue, publish_forever
from .worker import run_once

SettingsDep = Annotated[Settings, Depends(get_settings)]


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    app.state.persona_creations = asyncio.Semaphore(2)
    async with database_pool():
        if get_settings().chat_worker_mode == "db":
            yield
            return
        queue = Queue()
        await queue.check()
        publisher = asyncio.create_task(publish_forever(queue))
        try:
            yield
        finally:
            publisher.cancel()
            with suppress(asyncio.CancelledError):
                await publisher


app = FastAPI(title="Ureka Chat", version="0.1.0", lifespan=lifespan)
register_errors(app)
app.include_router(health_router)
app.include_router(router)
app.include_router(internal)
app.include_router(chat_router)
app.state.run_worker_once = run_once
install_observability(app)


@app.middleware("http")
async def api_docs_visibility(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    if (
        request.url.path.rstrip("/") in {"/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"}
        and not get_settings().api_docs_enabled
    ):
        return error_response(request, DomainError(404, "COMMON_NOT_FOUND", ""))
    return await call_next(request)


@app.get("/internal/bootstrap")
def bootstrap(settings: SettingsDep) -> dict:
    """Initial execution metadata; never expose this path through external Ingress."""
    return {
        "service": settings.service_name,
        "status": "local-implementation",
        "businessFeatures": "must-local",
    }


def contract_openapi() -> JsonObject:
    if app.openapi_schema is None:
        document = get_openapi(title=app.title, version=app.version, routes=app.routes)
        for methods in document["paths"].values():
            for operation in methods.values():
                if isinstance(operation, dict) and "responses" in operation:
                    operation["responses"].pop("422", None)
        app.openapi_schema = document
    return app.openapi_schema


app.openapi = contract_openapi
