import logging
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """환경변수 → 설정. 값은 저장소 루트 .env (커밋 안 함) 또는 실행 환경에서 읽는다."""

    model_config = SettingsConfigDict(
        env_file=Path(__file__).resolve().parents[1] / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    ai_mode: str = "disabled"
    ai_api_key: SecretStr = SecretStr("")
    ai_base_url: str = "https://generativelanguage.googleapis.com"
    ai_persona_model: str = "gemini-3.1-flash-lite"
    ai_max_attempts: int = Field(default=3, ge=1, le=4)

    guest_genre_daily_limit: int = Field(default=200, ge=1, le=2147483647)

    chat_recommend_notice_context_enabled: bool = False
    chat_agent_person_enabled: bool = False
    chat_click_preference_enabled: bool = False
    chat_country_preferences_enabled: bool = False
    chat_preference_events_enabled: bool = False
    service_name: str = "ureka-chat"
    chat_worker_mode: Literal["db", "sqs"] = "db"
    chat_sqs_queue_url: str = ""
    chat_worker_poll_interval_seconds: float = Field(default=0.5, gt=0, allow_inf_nan=False)
    chat_worker_maintenance_interval_seconds: float = Field(default=5.0, gt=0, allow_inf_nan=False)
    database_url: str = ""
    chat_api_db_pool_size: int = Field(default=5, ge=1)
    chat_worker_db_pool_size: int = Field(default=3, ge=1)
    chat_db_max_overflow: int = Field(default=0, ge=0)
    chat_db_pool_timeout_seconds: float = Field(default=3.0, gt=0, allow_inf_nan=False)
    chat_db_pool_pre_ping: bool = True
    auth_contract_mode: str = "jwt"
    api_docs_enabled: bool = False
    jwt_public_key: str = ""
    jwt_public_key_file: str = ""
    jwt_issuer: str = "ureka-auth"
    chat_metrics_token: SecretStr = SecretStr("")
    internal_service_token: str = Field(default="", validation_alias="INTERNAL_SERVICE_TOKEN")
    recommend_completion_reserve_seconds: float | None = Field(default=None, gt=0, lt=15, allow_inf_nan=False)
    recommend_watched_content_ids_enabled: bool = False
    recommend_base_url: str = "http://recommend:8080"
    agent_base_url: str = "http://agent:8080"
    content_base_url: str = "http://content:8080"

    legacy_internal_token: str = Field(
        default="", validation_alias="INTERNAL_TOKEN", exclude=True, repr=False
    )

    @model_validator(mode="after")
    def use_legacy_internal_token(self) -> "Settings":
        if (
            "internal_service_token" not in self.model_fields_set
            and "legacy_internal_token" in self.model_fields_set
        ):
            self.internal_service_token = self.legacy_internal_token
            logging.getLogger(__name__).warning(
                "INTERNAL_TOKEN is deprecated; use INTERNAL_SERVICE_TOKEN instead"
            )
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
