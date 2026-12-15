"""Consumer-side validation for ureka-docs recommend-rag-v1. No LLM interpretation here."""

import json
import unicodedata
from datetime import datetime
from typing import Annotated, Literal, Self, get_args
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.schemas.chat import Conditions

Nonblank = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Ids = Annotated[list[str], Field(max_length=100)]
Ints = Annotated[list[Annotated[int, Field(gt=0)]], Field(max_length=100)]
Names = Annotated[list[Nonblank], Field(max_length=100)]
Source = Literal["FINAL_OVERRIDE", "CURRENT_TEXT", "SCREEN_SELECTION", "PREVIOUS_INTERPRETATION", "POLICY"]
Evidence = Literal["overview", "tags", "situations", "genres", "runtime", "cast"]


def canonical_ids(values: list[str]) -> None:
    if len(values) != len(set(values)) or any(str(UUID(x)) != x for x in values):
        raise ValueError("Noncanonical or duplicate identifiers")


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class ClickPreferenceItem(StrictModel):
    contentId: str
    weight: Annotated[int, Field(ge=1, le=100)]


class ClickPreference(StrictModel):
    version: Literal["click-pref-v1"]
    clicks: Annotated[list[ClickPreferenceItem], Field(max_length=30)]
    ignoredContentIds: Annotated[list[str], Field(max_length=200)]
    computedAt: Annotated[str, StringConstraints(pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")]

    @model_validator(mode="after")
    def validate_summary(self) -> Self:
        canonical_ids([click.contentId for click in self.clicks] + self.ignoredContentIds)
        datetime.fromisoformat(self.computedAt)
        return self


class PublicConditions(Conditions):
    @model_validator(mode="after")
    def identifiers(self) -> Self:
        for key in ("genreIds", "situationIds", "moodIds"):
            values = getattr(self, key)
            if values is not None:
                if len(values) > 100:
                    raise ValueError("Too many conditions")
                canonical_ids(values)
        return self


CountryCodes = Annotated[
    list[Annotated[str, StringConstraints(pattern=r"^[A-Z]{2}$")]], Field(max_length=100)
]
LanguageCodes = Annotated[
    list[Annotated[str, StringConstraints(pattern=r"^[a-z]{2}$")]], Field(max_length=100)
]


class PersonRef(StrictModel):
    personId: Annotated[str, StringConstraints(pattern=r"^[1-9][0-9]{0,17}$")]
    name: str = Field(min_length=1, max_length=100)
    role: Literal["DIRECTOR"] | None = None

    @model_validator(mode="after")
    def validate_name(self) -> Self:
        if "role" in self.model_fields_set and self.role is None:
            raise ValueError("role cannot be null")
        if self.name.strip() != self.name:
            raise ValueError("Person name has surrounding whitespace")
        return self


class Filters(StrictModel):
    media: Literal["movie", "series", "variety", "tv"] | None = None
    genresAny: Ints | None = None
    genresAll: Ints | None = None
    genresNone: Ints | None = None
    runtimeMin: int | None = Field(default=None, ge=0, le=600)
    runtimeMax: int | None = Field(default=None, ge=0, le=600)
    kidsSafe: bool | None = None
    ratingMax: Literal["ALL", "12", "15", "19"] | None = None
    countries: CountryCodes | None = None
    languages: LanguageCodes | None = None
    countriesNone: CountryCodes | None = None
    languagesNone: LanguageCodes | None = None
    releaseYearMin: int | None = Field(default=None, ge=1, le=9999)
    releaseYearMax: int | None = Field(default=None, ge=1, le=9999)
    seasonsMin: int | None = Field(default=None, ge=0)
    seasonsMax: int | None = Field(default=None, ge=0)
    episodesMin: int | None = Field(default=None, ge=0)
    episodesMax: int | None = Field(default=None, ge=0)
    people: Names | None = None
    personRefs: Annotated[list[PersonRef], Field(min_length=1, max_length=100)] | None = None
    referenceTitles: Names | None = None
    excludeTitles: Names | None = None
    scopeNote: Literal["episode"] | None = None

    @model_validator(mode="after")
    def fields_and_ranges(self) -> Self:
        for name in self.model_fields_set:
            value = getattr(self, name)
            if (
                value is None
                or name != "personRefs"
                and isinstance(value, list)
                and len(value) != len(set(value))
            ):
                raise ValueError("Null or duplicate filter")
        if self.personRefs is not None:
            names = {ref.name for ref in self.personRefs}
            ids = {ref.personId for ref in self.personRefs}
            if len(names) != len(self.personRefs) or len(ids) != len(self.personRefs):
                raise ValueError("Duplicate person reference")
            if not names.issubset(self.people or ()):
                raise ValueError("Person reference must match a people filter")
        for included, excluded in (("countries", "countriesNone"), ("languages", "languagesNone")):
            if excluded not in self.model_fields_set:
                continue
            codes = getattr(self, excluded)
            if not codes or set(codes).intersection(getattr(self, included) or ()):
                raise ValueError("Empty exclusion or overlapping included and excluded codes")
        for stem in ("runtime", "releaseYear", "seasons", "episodes"):
            lo, hi = getattr(self, stem + "Min"), getattr(self, stem + "Max")
            if lo is not None and hi is not None and lo > hi:
                raise ValueError("Invalid filter range")
        return self


def is_search_interpretation(intent: object, query: object) -> bool:
    return intent in ("recommend", "refine") or (
        intent == "title_search" and isinstance(query, str) and bool(query.strip())
    )


class RagInterpretation(StrictModel):
    schemaVersion: Literal["interpretation-v1"]
    intent: Literal["recommend", "refine", "clarify", "title_search", "out_of_scope"]
    filters: Filters
    semanticQuery: str = Field(max_length=2000)
    effectiveConditions: PublicConditions
    conditionSources: dict[str, Source]

    @model_validator(mode="after")
    def state(self) -> Self:
        if unicodedata.normalize("NFC", self.semanticQuery) != self.semanticQuery:
            raise ValueError("Noncanonical query")
        if self.intent in {"recommend", "refine"} and not self.semanticQuery.strip():
            raise ValueError("Missing semantic query")
        values = {
            "filters": self.filters.model_dump(exclude_unset=True),
            "effectiveConditions": self.effectiveConditions.model_dump(exclude_unset=True),
        }
        for key in self.conditionSources:
            group, _, field = key.partition(".")
            if group not in values or field not in values[group]:
                raise ValueError("Unknown condition source")
        if (
            len(
                json.dumps(
                    self.model_dump(exclude_unset=True), ensure_ascii=False, separators=(",", ":")
                ).encode("utf-8")
            )
            > 32768
        ):
            raise ValueError("Interpretation too large")
        if self.filters.media in {"series", "variety"} and any(
            x in values[group]
            for group, x in (
                ("filters", "runtimeMin"),
                ("filters", "runtimeMax"),
                ("effectiveConditions", "minRuntimeMinutes"),
                ("effectiveConditions", "maxRuntimeMinutes"),
            )
        ):
            raise ValueError("TV runtime must be removed")
        return self


class RagPick(StrictModel):
    contentId: str
    reason: Nonblank
    # Legacy producer field. An omitted field is accepted, but an explicit value must be valid.
    evidence: list[Evidence] = Field(default_factory=list, min_length=1, max_length=6)

    @model_validator(mode="after")
    def identity(self) -> Self:
        canonical_ids([self.contentId])
        if len(set(self.evidence)) != len(self.evidence):
            raise ValueError("Duplicate evidence")
        return self


class PromptVersions(StrictModel):
    interpret: Nonblank | None
    generate: Nonblank | None
    backfill: Nonblank | None


class StageMetrics(StrictModel):
    attempts: int = Field(ge=0, le=4)
    latencyMs: float | None = Field(default=None, ge=0)
    inputTokens: float | None = Field(default=None, ge=0)
    outputTokens: float | None = Field(default=None, ge=0)
    estimatedCostUsd: float | None = Field(default=None, ge=0)


class IgnoredCondition(StrictModel):
    field: Nonblank
    reason: Literal["TV_RUNTIME_UNAVAILABLE"]


class RagMetadata(StrictModel):
    resultCount: int = Field(ge=0, le=3)
    promptVersions: PromptVersions
    modelVersion: Nonblank
    mappingVersion: Nonblank | None
    policyVersion: Nonblank | None
    embeddingProfile: dict | None
    mock: bool
    execution: dict[Literal["interpret", "embedding", "search", "generate", "backfill"], StageMetrics]
    ignoredConditions: list[IgnoredCondition]


ConditionNoticeCode = Literal[
    "REFERENCE_TITLE_UNSUPPORTED",
    "EXCLUDE_TITLE_UNSUPPORTED",
    "EPISODE_TARGET_UNSUPPORTED",
    "TV_RUNTIME_UNSUPPORTED",
]


ChangeNoticeCode = Literal["CONDITION_LIMIT_EXCEEDED", "CONDITION_TARGET_UNSPECIFIED"]
UNSUPPORTED_NOTICE_CODES = frozenset(get_args(ConditionNoticeCode))
CHANGE_NOTICE_CODES = frozenset(get_args(ChangeNoticeCode))


class RagResponse(StrictModel):
    contractVersion: Literal["recommend-rag-v1"]
    responseType: Literal["RECOMMEND", "CLARIFY", "OUT_OF_SCOPE", "CONDITION_NOTICE"]
    recommendations: list[RagPick] | None = Field(max_length=3)
    notice: Nonblank | None
    messageCode: (
        Literal["M1", "M3", "M5", "TITLE_SEARCH_UNAVAILABLE"] | ConditionNoticeCode | ChangeNoticeCode | None
    )
    aiGenerated: bool
    shortage: bool
    suggestedGenres: Ids
    interpretation: RagInterpretation
    metadata: RagMetadata

    @model_validator(mode="after")
    def branch(self) -> Self:
        canonical_ids(self.suggestedGenres)
        if self.responseType != "CONDITION_NOTICE" and self.metadata.ignoredConditions and not self.notice:
            raise ValueError("Ignored runtime requires a policy notice")
        kind, intent = self.responseType, self.interpretation.intent
        search_intent = is_search_interpretation(intent, self.interpretation.semanticQuery)
        if kind == "RECOMMEND":
            if self.recommendations is None or not search_intent:
                raise ValueError("Invalid recommendation branch")
            count = len(self.recommendations)
            canonical_ids([x.contentId for x in self.recommendations])
            if self.shortage != (count < 3) or self.metadata.resultCount != count:
                raise ValueError("Result count mismatch")
            if count < 3 and self.notice is None:
                raise ValueError("Shortage notice required")
            if (
                (count == 0 and self.messageCode != "M1")
                or (count > 0 and self.messageCode not in {None, "M5"})
                or (self.messageCode == "M5" and self.aiGenerated)
            ):
                raise ValueError("Invalid recommendation message")
        else:
            if (
                self.recommendations is not None
                or self.shortage
                or self.suggestedGenres
                or self.metadata.resultCount
            ):
                raise ValueError("Nonrecommendation carries cards")
            if any(
                x is not None
                for x in (
                    self.metadata.mappingVersion,
                    self.metadata.policyVersion,
                    self.metadata.embeddingProfile,
                    self.metadata.promptVersions.generate,
                    self.metadata.promptVersions.backfill,
                )
            ):
                raise ValueError("Nonsearch response carries search versions")
            if kind == "CLARIFY":
                if (
                    intent != "clarify"
                    or not self.notice
                    or self.messageCode is not None
                    or not self.aiGenerated
                ):
                    raise ValueError("Invalid clarification")
            elif kind == "CONDITION_NOTICE":
                if (
                    not search_intent
                    or self.notice is not None
                    or self.aiGenerated
                    or set(self.metadata.execution) != {"interpret"}
                ):
                    raise ValueError("Invalid condition notice")
                is_change_notice = self.messageCode in CHANGE_NOTICE_CODES
                if is_change_notice and self.metadata.ignoredConditions:
                    raise ValueError("Invalid change notice metadata")
                if is_change_notice:
                    return self
                filters = self.interpretation.filters
                conditions = self.interpretation.effectiveConditions
                candidates = (
                    (filters.scopeNote == "episode", "EPISODE_TARGET_UNSUPPORTED"),
                    (bool(filters.referenceTitles), "REFERENCE_TITLE_UNSUPPORTED"),
                    (bool(filters.excludeTitles), "EXCLUDE_TITLE_UNSUPPORTED"),
                    (
                        filters.media == "tv"
                        and any(
                            value is not None
                            for value in (
                                filters.runtimeMin,
                                filters.runtimeMax,
                                conditions.minRuntimeMinutes,
                                conditions.maxRuntimeMinutes,
                            )
                        ),
                        "TV_RUNTIME_UNSUPPORTED",
                    ),
                )
                # During the title-search rollout, either priority can have produced the notice.
                matched_codes = [code for matched, code in candidates if matched]
                without_titles = [
                    code
                    for code in matched_codes
                    if code not in {"REFERENCE_TITLE_UNSUPPORTED", "EXCLUDE_TITLE_UNSUPPORTED"}
                ]
                expected_codes = {*matched_codes[:1], *without_titles[:1]}
                if self.messageCode not in expected_codes:
                    raise ValueError("Condition notice code does not match interpretation")
            elif (
                self.notice is not None
                or self.aiGenerated
                or (
                    (intent, self.messageCode)
                    not in {("out_of_scope", "M3"), ("title_search", "TITLE_SEARCH_UNAVAILABLE")}
                )
            ):
                raise ValueError("Invalid out-of-scope response")
        return self
