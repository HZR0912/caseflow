from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

Identifier = Annotated[str, Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_-]+$")]
Name = Annotated[str, Field(min_length=1, max_length=100, pattern=r"^\S(?:.*\S)?$")]
Permission = Literal["read", "write", "admin"]
Cents = Annotated[int, Field(strict=True, gt=0, le=100_000_000)]


class MockSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="MOCKCORP_", env_file=".env", extra="ignore")
    faults_enabled: bool = False
    fault_delay_s: float = Field(default=1.0, ge=0, le=10)
    initial_balance_cents: int = Field(default=100_000, ge=0)
    code_seat_limit: int = Field(default=3, ge=1)
    allowed_email_domains: list[str] = Field(
        default_factory=lambda: ["example.com", "mockcorp.test", "r2.example.com"]
    )
    # 供应方校验调用授权用的共享密钥。与 CaseFlow 的 EXECUTION_ENCRYPTION_KEY 分开：
    # 前者只证明“这次调用被批准”，后者负责加密执行载荷。
    provider_grant_secret: SecretStr = Field(default=SecretStr(""), repr=False)


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class CreateUser(Input):
    username: Identifier
    display_name: Name


class CreateMailbox(Input):
    user_id: Identifier
    email: str = Field(min_length=3, max_length=254, pattern=r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+$")


class ResetPassword(Input):
    new_password: SecretStr = Field(min_length=12, max_length=128)


class CreateRepo(Input):
    name: Identifier


class InviteMember(Input):
    user_id: Identifier
    permission: Permission = "read"


class SetPermission(Input):
    permission: Permission


class CreateProject(Input):
    key: str = Field(pattern=r"^[A-Z][A-Z0-9]{1,15}$")
    name: Name


class CreateTicket(Input):
    project_id: Identifier
    title: Name
    assignee_id: Identifier | None = None


class AssignTickets(Input):
    ticket_ids: list[Identifier] = Field(min_length=1, max_length=100)
    user_id: Identifier


class CreateOrder(Input):
    item: Name
    quantity: int = Field(strict=True, ge=1, le=1000)
    unit_price_cents: Cents
    # P7: when present the signed quote is authoritative. The body price must
    # equal the quoted price or the supplier rejects the order.
    quote: str | None = Field(default=None, min_length=1, max_length=8192)


class BindSeat(Input):
    order_id: Identifier
    user_id: Identifier


class Refund(Input):
    order_id: Identifier
    amount_cents: Cents
    case_id: str | None = Field(
        default=None,
        pattern=r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$",
        exclude_if=lambda value: value is None,
    )
    review_id: Identifier | None = Field(default=None, exclude_if=lambda value: value is None)
    proof_digest: str | None = Field(
        default=None, pattern=r"^[0-9a-f]{64}$", exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def seat_refund_binding(self):
        if bool(self.case_id) != bool(self.proof_digest) or (self.review_id and not self.case_id):
            raise ValueError("seat_refund_proof_required")
        return self


class CompensationRequest(Input):
    source_key: str = Field(pattern=r"^[A-Za-z0-9._:-]{1,200}$")
    operation: str = Field(pattern=r"^[a-z]+\.[a-z_]+$")
