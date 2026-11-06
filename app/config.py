from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """환경변수 → 설정. 값은 저장소 루트 .env (커밋 안 함) 또는 실행 환경에서 읽는다."""

    model_config = SettingsConfigDict(
        env_file=Path(__file__).resolve().parents[1] / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    service_name: str = "ureka-chat"
    database_url: str = ""
    auth_contract_mode: str = "disabled"
    jwt_public_key: str = ""
    jwt_public_key_file: str = ""
    jwt_issuer: str = "ureka-local"
    jwt_audience: str = "ureka-chat"
    internal_token: str = ""
    recommend_base_url: str = "http://recommend:8080"
    content_base_url: str = "http://content:8080"


@lru_cache
def get_settings() -> Settings:
    return Settings()
