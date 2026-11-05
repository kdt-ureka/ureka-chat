from typing import Annotated

from fastapi import Depends, FastAPI

from .config import Settings, get_settings

SettingsDep = Annotated[Settings, Depends(get_settings)]

app = FastAPI(title="Ureka Chat", version="0.1.0")


@app.get("/healthz")
def healthz() -> dict:
    """프로세스가 살아 있는지만 본다."""
    return {"status": "ok"}


@app.get("/readyz")
def readyz() -> dict:
    """앱 준비 상태만 본다. DB·Redis·다른 서비스 의존성 검사는 연결을 구현할 때 추가한다."""
    return {"status": "ok"}


@app.get("/internal/bootstrap")
def bootstrap(settings: SettingsDep) -> dict:
    """초기 실행 확인용. 업무 API가 아니며 외부 Ingress에 노출하지 않는다."""
    return {"service": settings.service_name, "status": "bootstrap", "businessFeatures": "not-implemented"}
