from datetime import datetime
from typing import Generic, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, JsonValue, SerializerFunctionWrapHandler, field_serializer
from pydantic.json_schema import SkipJsonSchema

from app.services.usage import KST

T = TypeVar("T")


class PublicModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    @field_serializer("*", mode="wrap", check_fields=False)
    def public_value(self, value: object, handler: SerializerFunctionWrapHandler) -> JsonValue:
        if isinstance(value, datetime):
            value = value.astimezone(KST)
        return handler(value)


class Meta(PublicModel):
    requestId: str


class Envelope(PublicModel, Generic[T]):
    data: T
    meta: Meta


class ErrorInfo(PublicModel):
    code: str
    message: str
    details: list[dict[str, str]]


class ErrorEnvelope(PublicModel):
    error: ErrorInfo
    meta: Meta


class Content(PublicModel):
    model_config = ConfigDict(extra="ignore")
    contentId: str
    title: str
    originalTitle: str | None = None
    releaseYear: int | None = None
    contentTypeId: str | None = None
    genreIds: list[str] = Field(default_factory=list)
    runtimeMinutes: int | None = None
    description: str = ""
    posterUrl: str | None = None
    backdropUrl: str | None = None
    certification: str | None = None
    directors: list[dict[str, JsonValue]] = Field(default_factory=list)
    cast: list[dict[str, JsonValue]] = Field(default_factory=list)


class WatchProvider(PublicModel):
    ottProviderId: str
    code: str = ""
    name: str = ""
    available: bool


class Card(PublicModel):
    content: Content
    reason: str
    watchProviders: list[WatchProvider]
    externalRating: JsonValue = None


class Recommendation(PublicModel):
    recommendationId: str
    personaId: str
    items: list[Card] = Field(max_length=3)
    shortage: bool
    aiGenerated: bool
    createdAt: datetime


class RecommendationData(PublicModel):
    recommendation: Recommendation


class PublicPreferences(PublicModel):
    genreIds: list[str]
    ottProviderIds: list[str]
    eraIds: list[str]
    countryCodes: list[str]


class Persona(PublicModel):
    personaId: str
    type: Literal["SYSTEM", "CUSTOM"]
    name: str
    description: str
    preferences: PublicPreferences | None


class PersonaData(PublicModel):
    persona: Persona


class PersonaList(PublicModel):
    systemPersonas: list[Persona]
    customPersona: Persona | None


class Quota(PublicModel):
    limit: int
    used: int
    remaining: int
    resetsAt: datetime


class QuotaData(PublicModel):
    chatQuota: Quota
    genreRecommendationQuota: Quota


class Conversation(PublicModel):
    conversationId: str
    personaId: str
    personaType: Literal["SYSTEM", "CUSTOM"]
    title: str
    lastMessageAt: datetime | None
    updatedAt: datetime


class AgentAlternative(PublicModel):
    index: int
    type: Literal["GENRE", "PERSON"]
    name: str
    role: Literal["DIRECTOR"] | SkipJsonSchema[None] = None


class ConversationData(PublicModel):
    conversation: Conversation
    agentAlternatives: list[AgentAlternative] | SkipJsonSchema[None] = None


class ConversationList(PublicModel):
    items: list[Conversation]
    nextCursor: str | None
    conversationCount: int
    conversationLimit: int


class Message(PublicModel):
    messageId: str
    role: Literal["USER", "ASSISTANT"]
    text: str
    status: Literal["PROCESSING", "COMPLETED", "FAILED"]
    recommendation: Recommendation | None
    createdAt: datetime | None = None


class MessageList(PublicModel):
    items: list[Message]
    nextCursor: str | None


class ChatReference(PublicModel):
    chatRequestId: str
    conversationId: str
    status: Literal["PROCESSING", "COMPLETED", "FAILED"]


class ChatReferenceData(PublicModel):
    chatRequest: ChatReference


class ChatState(ChatReference):
    quotaCharged: bool
    userMessageId: str | None
    assistantMessage: Message | None
    error: dict[str, str] | None
    createdAt: datetime


class ChatStateData(PublicModel):
    chatRequest: ChatState


class IgnoredContentData(PublicModel):
    contentId: str
    ignored: Literal[True]


class WatchData(PublicModel):
    contentId: str
    ottProviderId: str
    targetUrl: str
    watched: bool


ERROR_RESPONSES = {
    status: {"model": ErrorEnvelope} for status in (400, 401, 403, 404, 405, 409, 429, 500, 502, 503, 504)
}


class ActivityData(PublicModel):
    watchedCount: int = Field(ge=0)


class PreferencesData(PublicModel):
    preferences: PublicPreferences
