"""Chat consumer for INT-AGENT-001."""

import asyncio
from typing import Annotated, Literal, Self
from uuid import UUID

from fastapi import FastAPI
from pydantic import Field, StringConstraints, ValidationError, model_validator

from app.adapters.providers import call_provider
from app.errors import DomainError
from app.schemas.rag import PersonRef, StrictModel

PersonId = Annotated[str, StringConstraints(pattern=r"^[1-9][0-9]*$")]
NonemptyText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
NonnegativeInt = Annotated[int, Field(ge=0)]
PositiveInt = Annotated[int, Field(gt=0)]
JUDGMENT_TIMEOUT_SECONDS = 5.0


class OpenedContent(StrictModel):
    contentId: UUID = Field(strict=False)
    source: Literal["SEARCH", "PERSON", "OTHER"]
    personId: PersonId | None = None

    @model_validator(mode="after")
    def validate_source(self) -> Self:
        if (self.source == "PERSON") != (self.personId is not None):
            raise ValueError("personId is required only for PERSON")
        return self


class ClickedPerson(StrictModel):
    personId: PersonId
    count: PositiveInt


class VisitSignals(StrictModel):
    openedContents: list[OpenedContent]
    clickedPeople: list[ClickedPerson]
    searchCount: NonnegativeInt

    def agent_payload(self) -> dict:
        opened: dict[UUID, OpenedContent] = {}
        for item in self.openedContents:
            previous = opened.pop(item.contentId, None)
            opened[item.contentId] = (
                previous if previous and previous.source == "PERSON" and item.source != "PERSON" else item
            )

        clicks: dict[str, int] = {}
        for item in self.clickedPeople:
            clicks[item.personId] = clicks.pop(item.personId, 0) + item.count

        return {
            "openedContents": [item.model_dump(mode="json") for item in list(opened.values())[-50:]],
            "clickedPeople": [
                {"personId": person_id, "count": count}
                for person_id, count in sorted(reversed(list(clicks.items())), key=lambda item: -item[1])[:20]
            ],
            "searchCount": self.searchCount,
        }


class JudgmentKeyword(StrictModel):
    type: Literal["GENRE", "PERSON"]
    name: str
    personId: PersonId | None = None
    role: Literal["DIRECTOR"] | None = None

    @model_validator(mode="after")
    def validate_type(self) -> Self:
        if not self.name.strip():
            raise ValueError("Keyword name must not be blank")
        if self.type == "GENRE":
            self.name = self.name.strip()
        if self.type == "PERSON":
            PersonRef(personId=self.personId, name=self.name)
        if self.type == "GENRE" and "personId" in self.model_fields_set:
            raise ValueError("GENRE must omit personId")
        if "role" in self.model_fields_set and (self.type != "PERSON" or self.role is None):
            raise ValueError("role is allowed only for PERSON and must be DIRECTOR")
        return self

    def identity(self) -> tuple[str, str | None]:
        return self.type, self.personId if self.type == "PERSON" else self.name


class JudgmentExecution(StrictModel):
    attempts: PositiveInt
    latencyMs: NonnegativeInt
    inputTokens: NonnegativeInt | None = None
    outputTokens: NonnegativeInt | None = None


class JudgmentMetadata(StrictModel):
    promptVersion: NonemptyText
    modelVersion: NonemptyText
    execution: JudgmentExecution | None = None


class JudgmentResponse(StrictModel):
    action: Literal["RECOMMEND", "NONE"]
    keyword: JudgmentKeyword | None = None
    alternatives: list[JudgmentKeyword] | None = Field(default=None, min_length=1, max_length=2)
    reasonCode: Literal[
        "JUDGED",
        "DISABLED",
        "CALL_LIMIT_EXCEEDED",
        "CONTENT_FAILED",
        "LLM_RATE_LIMITED",
        "LLM_FAILED",
        "INVALID_OUTPUT",
    ]
    metadata: JudgmentMetadata

    @model_validator(mode="after")
    def validate_action(self) -> Self:
        if self.action == "RECOMMEND":
            if self.keyword is None or self.reasonCode != "JUDGED":
                raise ValueError("RECOMMEND requires a judged keyword")
        elif "keyword" in self.model_fields_set:
            raise ValueError("NONE must omit keyword")
        if "alternatives" in self.model_fields_set:
            if self.alternatives is None or self.keyword is None:
                raise ValueError("alternatives require a recommendation and a nonempty list")
            identities = {item.identity() for item in [self.keyword, *self.alternatives]}
            if len(identities) != len(self.alternatives) + 1:
                raise ValueError("alternative keywords must be distinct")
        return self


async def request_dwell_judgment(app: FastAPI, signals: VisitSignals) -> JudgmentResponse | None:
    """Return None on transport, HTTP or schema failure. The visit owner must record that as NONE."""
    try:
        async with asyncio.timeout(JUDGMENT_TIMEOUT_SECONDS):
            data = await call_provider(
                app,
                "agent",
                "POST",
                "/internal/v1/dwell-judgments",
                body=signals.agent_payload(),
                timeout=JUDGMENT_TIMEOUT_SECONDS,
            )
            return JudgmentResponse.model_validate(data)
    except (DomainError, TimeoutError, ValidationError):
        return None
