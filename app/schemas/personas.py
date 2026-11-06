from pydantic import BaseModel, ConfigDict, Field, field_validator


class Preferences(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    genreIds: list[str] = Field(min_length=3)
    ottProviderIds: list[str] = Field(default_factory=list)
    eraIds: list[str] = Field(default_factory=list)

    @field_validator("genreIds", "ottProviderIds", "eraIds")
    @classmethod
    def distinct(cls, values: list[str]) -> list[str]:
        if len(set(values)) != len(values):
            raise ValueError("IDs must be distinct")
        return values


class EditedPreferences(Preferences):
    ottProviderIds: list[str]


class PreferenceEdit(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    preferences: EditedPreferences
