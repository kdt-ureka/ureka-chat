from __future__ import annotations

import unicodedata
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, GetJsonSchemaHandler, field_validator, model_validator
from pydantic.json_schema import JsonSchemaValue, SkipJsonSchema
from pydantic_core import CoreSchema


class Conditions(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    genreIds: list[str] | None = None
    situationIds: list[str] | None = None
    moodIds: list[str] | None = None
    minRuntimeMinutes: int | None = Field(default=None, ge=0, le=600)
    maxRuntimeMinutes: int | None = Field(default=None, ge=0, le=600)
    excludeWatched: bool | None = None

    @classmethod
    def __get_pydantic_json_schema__(
        cls, core_schema: CoreSchema, handler: GetJsonSchemaHandler
    ) -> JsonSchemaValue:
        schema = handler(core_schema)
        for prop in schema.get("properties", {}).values():
            alternatives = prop.pop("anyOf", None)
            if alternatives:
                prop.update(next(x for x in alternatives if x.get("type") != "null"))
            prop.pop("default", None)
        return schema

    @model_validator(mode="after")
    def check(self) -> Conditions:
        if any(getattr(self, key) is None for key in self.model_fields_set):
            raise ValueError("Explicit null is not a condition reset")
        if (
            self.minRuntimeMinutes is not None
            and self.maxRuntimeMinutes is not None
            and self.minRuntimeMinutes > self.maxRuntimeMinutes
        ):
            raise ValueError("invalid runtime range")
        for field in (self.genreIds, self.situationIds, self.moodIds):
            if field is not None and len(field) != len(set(field)):
                raise ValueError("duplicate IDs")
        return self


class ChatInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    text: str = Field(min_length=1, max_length=2000)
    conditions: Conditions = Field(default_factory=Conditions)
    finalOverrides: Conditions = Field(default_factory=Conditions)

    @field_validator("text", mode="before")
    @classmethod
    def normalized_text(cls, value: object) -> str:
        if not isinstance(value, str):
            raise ValueError("text must be a string")
        value = unicodedata.normalize("NFC", value).strip()
        if not 1 <= len(value) <= 2000:
            raise ValueError("text must be 1..2000 characters")
        return value


class GenreInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    genreIds: list[str] = Field(min_length=3)

    @field_validator("genreIds")
    @classmethod
    def distinct_genres(cls, values: list[str]) -> list[str]:
        if len(values) != len(set(values)):
            raise ValueError("IDs must be distinct")
        return values

    personaId: str
    previousRecommendationId: str | None = None
    conditions: Conditions = Field(default_factory=Conditions)
    finalOverrides: Conditions = Field(default_factory=Conditions)

    @field_validator("personaId", "previousRecommendationId")
    @classmethod
    def identifier(cls, value: str | None) -> str | None:
        return str(UUID(value)) if value is not None else None


class WatchInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ottProviderId: UUID
    recommendationRunId: UUID | SkipJsonSchema[None] = None

    @field_validator("recommendationRunId")
    @classmethod
    def validate_recommendation_run(cls, value: UUID | None) -> UUID:
        if value is None:
            raise ValueError("recommendationRunId must be a UUID when provided")
        return value


class ConversationChatInput(ChatInput):
    conversationId: UUID | None = Field()
    agentAlternativeIndex: Annotated[int, Field(ge=0)] | SkipJsonSchema[None] = None

    @field_validator("agentAlternativeIndex")
    @classmethod
    def validate_alternative_index(cls, value: int | None) -> int:
        if value is None:
            raise ValueError("agentAlternativeIndex cannot be null")
        return value

    @field_validator("conversationId", mode="before")
    @classmethod
    def parse_conversation_id(cls, value: object) -> UUID | None:
        if value is None or isinstance(value, UUID):
            return value
        if not isinstance(value, str):
            raise ValueError("conversationId must be a UUID or null")
        return UUID(value)


CONVERSATION_TITLE_MAX = 60


class ConversationTitleInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    title: str

    @field_validator("title")
    @classmethod
    def validate_title(cls, value: str) -> str:
        if any(unicodedata.category(char) == "Cc" or char in "\u2028\u2029" for char in value):
            raise ValueError("title cannot contain line breaks or control characters")
        title = unicodedata.normalize("NFC", value).strip()
        if not 1 <= len(title) <= CONVERSATION_TITLE_MAX:
            raise ValueError("title must be 1..60 characters")
        return title
