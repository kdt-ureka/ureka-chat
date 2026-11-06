from typing import Annotated

from fastapi import Depends, FastAPI
from fastapi.openapi.utils import get_openapi

from app.types import JsonObject

from .api.chat_routes import router as chat_router
from .api.errors import register_errors
from .api.health import router as health_router
from .api.routes import internal, router
from .config import Settings, get_settings
from .observability import install_observability
from .worker import run_once

SettingsDep = Annotated[Settings, Depends(get_settings)]
app = FastAPI(title="Ureka Chat", version="0.1.0")
register_errors(app)
app.include_router(health_router)
app.include_router(router)
app.include_router(internal)
app.include_router(chat_router)
app.state.run_worker_once = run_once
install_observability(app)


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
