from datetime import datetime
from typing import Literal, NotRequired, TypedDict

from pydantic import JsonValue

from app.adapters.auth import Actor

JsonObject = dict[str, JsonValue]


class ContextMessage(TypedDict):
    role: str
    text: str


class ProviderInput(TypedDict):
    requestId: str
    personaType: str
    personaInstructions: str
    preferences: JsonObject
    text: str
    conditions: JsonObject
    conversationMessages: list[ContextMessage]
    excludedContentIds: list[str]
    targetCount: int


class InputSnapshot(TypedDict):
    screenConditions: NotRequired[JsonObject]
    finalOverrides: NotRequired[JsonObject]
    previousConditionNoticeCode: NotRequired[str]
    previousChangeNotApplied: NotRequired[bool]
    previousInterpretation: NotRequired[JsonObject | None]
    previousConditionNoticeCode: NotRequired[str]
    previousChangeNotApplied: NotRequired[Literal[True]]
    requestKind: NotRequired[str]
    contextMessageIds: list[str]
    providerInput: ProviderInput
    idempotencyId: NotRequired[str]
    selectedOttProviderIds: NotRequired[list[str]]


class WorkerJob(TypedDict):
    id: str
    owner: str
    actor: Actor
    persona: str
    conversation: str
    snapshot: InputSnapshot
    deadline: datetime
    recovered: bool
