"""Shared request envelope; each business owns a strict facts subtype and route."""

from datetime import date
from typing import Annotated
from uuid import UUID

from pydantic import Field, model_validator

from core.graph.contracts import StrictModel


def _default_request_date() -> date:
    return date.today()


class MemorySelection(StrictModel):
    session_id: UUID | None = None
    session_version: int | None = Field(default=None, ge=0)
    use_preferences: bool = False
    use_organization: bool = False


class RequestEnvelope(StrictModel):
    text: str = Field(min_length=1, max_length=4000)
    followups: list[Annotated[str, Field(min_length=1, max_length=2000)]] = Field(
        default_factory=list, max_length=8
    )
    today: date = Field(default_factory=_default_request_date)
    memory: MemorySelection | None = None
    auto_execute: bool = False
    confirmed_plan_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    auto_confirmation: str | None = Field(default=None, max_length=4096)

    @model_validator(mode="after")
    def bounded_conversation(self):
        if len(self.conversation_text) > 4000:
            raise ValueError("conversation_too_long")
        return self

    @property
    def conversation_text(self) -> str:
        return "\n".join([self.text, *self.followups])
