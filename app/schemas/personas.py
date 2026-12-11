import unicodedata
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

CountryCode = Annotated[str, StringConstraints(pattern=r"^[A-Z]{2}$")]


class Preferences(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    genreIds: list[str] = Field(min_length=3)
    ottProviderIds: list[str] = Field(default_factory=list)
    eraIds: list[str] = Field(default_factory=list)

    countryCodes: list[CountryCode] = Field(default_factory=list, max_length=100)

    @field_validator("genreIds", "ottProviderIds", "eraIds", "countryCodes")
    @classmethod
    def distinct(cls, values: list[str]) -> list[str]:
        if len(set(values)) != len(values):
            raise ValueError("IDs must be distinct")
        return values


class EditedPreferences(Preferences):
    ottProviderIds: list[str]


class PreferenceEdit(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: str | None = Field(default=None, min_length=1, max_length=20)
    preferences: EditedPreferences | None = None

    @field_validator("name", mode="before")
    @classmethod
    def normalize_name(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        if "\n" in value or "\r" in value:
            raise ValueError("Name must not contain line breaks")
        value = unicodedata.normalize("NFC", value).strip()
        if not 1 <= len(value) <= 20:
            raise ValueError("Name must contain 1 to 20 characters")
        return value

    @model_validator(mode="after")
    def nonempty_patch(self) -> "PreferenceEdit":
        if not self.model_fields_set or any(getattr(self, field) is None for field in self.model_fields_set):
            raise ValueError("Provide name or preferences without explicit null")
        return self


class OttEdit(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    ottProviderIds: list[str]

    @field_validator("ottProviderIds")
    @classmethod
    def valid_ids(cls, values: list[str]) -> list[str]:
        from uuid import UUID

        if len(set(values)) != len(values) or any(str(UUID(value)) != value for value in values):
            raise ValueError("IDs must be distinct canonical UUIDs")
        return values
