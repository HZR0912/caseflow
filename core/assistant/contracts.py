from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import Field, StrictBool, field_validator

from core.graph.contracts import StrictModel

Business = Literal["onboarding", "procurement", "offboarding", "role_change"]
ThinkingMode = Literal["fast", "deep"]


class ProcurementIntake(StrictModel):
    content: str = Field(min_length=1, max_length=4000)
    context: list[Annotated[str, Field(max_length=4000)]] = Field(
        default_factory=list, max_length=8
    )
    item_id: str | None = Field(default=None, max_length=80)
    unified: bool = False
    # Compatibility-only; continuation reads the server snapshot by intake_key.
    state: dict[str, Any] | None = None
    intake_key: UUID | None = None
    thinking_mode: ThinkingMode | None = Field(default=None, exclude_if=lambda v: v != "deep")


class ConversationCreate(StrictModel):
    business_type: Business
    procurement_intake: ProcurementIntake | None = Field(
        default=None, exclude_if=lambda v: v is None
    )


class Turn(StrictModel):
    turn_key: UUID
    expected_version: int = Field(ge=0)
    content: str = Field(min_length=1, max_length=4000)
    routing_key: UUID | None = Field(default=None, exclude_if=lambda v: v is None)
    intake_key: UUID | None = Field(default=None, exclude_if=lambda v: v is None)
    # D2 accepts explicit user facts, never claims that they came from a trusted tool.
    facts: dict[str, str | int | bool | None] = Field(default_factory=dict, max_length=30)
    thinking_mode: ThinkingMode | None = Field(default=None, exclude_if=lambda v: v != "deep")


class RestoreTurnTarget(StrictModel):
    turn_key: UUID


class RestoreInitialTarget(StrictModel):
    initial: StrictBool

    @field_validator("initial")
    @classmethod
    def initial_must_be_true(cls, value):
        if value is not True:
            raise ValueError("initial_must_be_true")
        return value


class ProcurementRestore(StrictModel):
    expected_version: int = Field(strict=True, ge=0)
    target: RestoreTurnTarget | RestoreInitialTarget


class Proposal(StrictModel):
    proposal_key: UUID
    expected_version: int = Field(ge=0)
    request: dict
    correction_id: str | None = Field(default=None, max_length=100)


class Confirmation(StrictModel):
    confirmation_key: UUID
    expected_version: int = Field(ge=0)
    revision: int = Field(ge=1)
    proposal_digest: str = Field(pattern=r"^[a-f0-9]{64}$")


class Submission(StrictModel):
    confirmation_id: UUID
