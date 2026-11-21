"""W5 的计划契约。步骤只能引用已声明的依赖，不允许任意工具或表达式。"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

Operation = Literal[
    "identity.create_user",
    "identity.create_mailbox",
    "code.invite_member",
    "ticket.create_ticket",
    "money.create_order",
    "money.bind_seat",
    "money.refund",
    "ticket.assign_tickets",
    "code.transfer_owner",
    "ticket.transfer_assignee",
    "code.revoke_member",
    "code.adjust_permission",
    "code.grant_member",
    "money.unbind_seat",
    "money.rebind_seat",
    "identity.soft_disable",
    "identity.restore_asset",
    "code.restore_asset",
    "ticket.restore_asset",
    "money.restore_asset",
]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ResourceVersionBinding(StrictModel):
    """P3 must populate these fields from trusted, complete observations."""

    system: Literal["identity", "code", "ticket", "money"]
    resource_id: str = Field(min_length=1)
    version: str = Field(min_length=1)
    expected_version: str = Field(min_length=1)
    snapshot_id: str = Field(min_length=1)
    observed_at: str = Field(min_length=1)
    state_digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class QuoteVersionBinding(StrictModel):
    """Contract only: P2 does not fetch quotes or authorize paid procurement."""

    provider_id: str = Field(min_length=1)
    quote_id: str = Field(min_length=1)
    version: str = Field(min_length=1)
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    quantity: int = Field(strict=True, gt=0)
    unit_price_cents: int = Field(strict=True, ge=0)
    total_cents: int = Field(strict=True, ge=0)
    valid_until: str = Field(min_length=1)

    @model_validator(mode="after")
    def consistent_total(self):
        if self.total_cents != self.quantity * self.unit_price_cents:
            raise ValueError("quote_total_mismatch")
        return self


class Ref(StrictModel):
    step: str
    field: Literal["id"] = "id"


class PlanStep(StrictModel):
    id: str = Field(pattern=r"^[a-z][a-z0-9_]{0,49}$")
    operation: Operation
    arguments: dict[str, str | int | list[str] | Ref]
    depends_on: list[str] = Field(default_factory=list, max_length=40)
    risk: Literal["low", "medium", "high"]
    reversibility: Literal["reversible", "compensable", "irreversible"]
    rollback: str
    evidence_ids: list[str] = Field(default_factory=list)
    saga_group: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]{0,49}$")


class Plan(StrictModel):
    steps: list[PlanStep] = Field(min_length=1, max_length=40)
    assumptions: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    saga_version: Literal[1] | None = None

    @model_validator(mode="after")
    def validate_dag(self):
        by_id = {step.id: step for step in self.steps}
        if len(by_id) != len(self.steps):
            raise ValueError("duplicate_step_id")
        for step in self.steps:
            if len(set(step.depends_on)) != len(step.depends_on):
                raise ValueError("duplicate_dependency")
            if any(dep not in by_id or dep == step.id for dep in step.depends_on):
                raise ValueError("unknown_or_self_dependency")
            for value in step.arguments.values():
                if isinstance(value, Ref) and value.step not in step.depends_on:
                    raise ValueError("reference_must_be_declared_dependency")
        self.ordered_steps()
        return self

    def ordered_steps(self) -> list[PlanStep]:
        remaining = list(self.steps)
        ordered: list[PlanStep] = []
        done: set[str] = set()
        while remaining:
            ready = [step for step in remaining if set(step.depends_on) <= done]
            if not ready:
                raise ValueError("cyclic_plan")
            for step in ready:
                ordered.append(step)
                done.add(step.id)
                remaining.remove(step)
        return ordered

    def mermaid(self) -> str:
        # 仅插入已校验的 ID/操作名，不把用户文本插入 Mermaid 语法。
        lines = ["flowchart TD"]
        for step in self.steps:
            lines.append(f'  {step.id}["{step.id}: {step.operation}"]')
            lines.extend(f"  {dep} --> {step.id}" for dep in step.depends_on)
        return "\n".join(lines)
