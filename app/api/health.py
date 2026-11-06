from fastapi import APIRouter
from fastapi.responses import JSONResponse

from app.repositories.database import probe_dependencies

router = APIRouter()


@router.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/readyz")
async def readyz() -> JSONResponse:
    dependencies_ready = await probe_dependencies()
    if not dependencies_ready:
        return JSONResponse({"status": "unavailable"}, status_code=503)
    return JSONResponse({"status": "ok"})
