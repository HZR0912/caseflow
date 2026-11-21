"""Versioned, closed lifecycle inputs. Authority comes from a registered case."""

from typing import Literal

from pydantic import AwareDatetime, Field, model_validator

from core.assets.contracts import System
from core.graph.contracts import StrictModel

Mode = Literal["offboarding", "role_change", "expiry", "onboarding_rollback"]


class ResourceKey(StrictModel):
    system: System
    resource_id: str = Field(min_length=1, max_length=210)

    def key(self):
        return self.system + "/" + self.resource_id


class LifecycleScope(StrictModel):
    department_id: str = Field(min_length=1, max_length=100)
    # Empty means all discovered assets only for offboarding. Other modes are explicit.
    resources: list[ResourceKey] = Field(default_factory=list, max_length=1000)
    retain: list[ResourceKey] = Field(default_factory=list, max_length=1000)

    @model_validator(mode="after")
    def unique(self):
        for values in (self.resources, self.retain):
            if len({r.key() for r in values}) != len(values):
                raise ValueError("duplicate_resource_scope")
        if {r.key() for r in self.resources} & {r.key() for r in self.retain}:
            raise ValueError("conflicting_resource_scope")
        return self


class Recipient(ResourceKey):
    account_id: str = Field(min_length=1, max_length=100)


class SourceReceipt(StrictModel):
    key: str = Field(pattern=r"^cf7:[0-9a-f]{64}$")
    request_id: str = Field(min_length=1, max_length=100)


class CaseWrite(StrictModel):
    schema_version: Literal[1] = 1
    mode: Mode
    subject_id: str = Field(min_length=1, max_length=100)
    scope: LifecycleScope
    effective_at: AwareDatetime
    source_request: str | None = Field(default=None, min_length=1, max_length=100)
    receipts: list[SourceReceipt] = Field(default_factory=list, max_length=40)
    authorization_valid_until: AwareDatetime | None = None
    formally_exited: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def bounded_mode(self):
        if self.mode != "offboarding" and not self.scope.resources:
            raise ValueError("differential_scope_required")
        if self.mode == "offboarding" and (self.scope.resources or self.scope.retain):
            raise ValueError("offboarding_requires_exhaustive_scope")
        if self.mode == "onboarding_rollback" and (
            not self.source_request
            or not self.receipts
            or any(r.request_id != self.source_request for r in self.receipts)
        ):
            raise ValueError("onboarding_source_receipts_required")
        if len({r.key for r in self.receipts}) != len(self.receipts):
            raise ValueError("duplicate_receipt")
        if self.formally_exited and self.mode != "offboarding":
            raise ValueError("exit_requires_offboarding")
        return self


class LifecycleRequest(StrictModel):
    schema_version: Literal[1] = 1
    case_id: str = Field(pattern=r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
    version: int = Field(strict=True, ge=1)
    mode: Mode
    subject_id: str = Field(min_length=1, max_length=100)
    scope: LifecycleScope
    effective_at: AwareDatetime
    source_request: str | None = None
    receipts: list[SourceReceipt] = Field(default_factory=list, max_length=40)
    snapshot_id: str = Field(pattern=r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
    recipient_mapping: list[Recipient] = Field(default_factory=list, max_length=40)
    undo_request_id: str | None = Field(default=None, min_length=1, max_length=100)
    supersedes: str | None = Field(default=None, min_length=1, max_length=100)
    auto_execute: bool = False
    confirmed_plan_digest: str | None = None
    auto_confirmation: str | None = None

    @model_validator(mode="after")
    def unique_recipients(self):
        if len({r.key() for r in self.recipient_mapping}) != len(self.recipient_mapping):
            raise ValueError("duplicate_recipient_mapping")
        return self


class Disposition(ResourceKey):
    discovery: Literal["discovered", "confirmed_absent", "unknown", "protected"]
    destination: Literal["retain", "transfer", "revoke", "grant", "pending_disposal", "blocked"]
    reason: str
    step_id: str | None = None
    actual: dict = Field(default_factory=dict)


FAILURE_POLICY = {
    "offboarding": "continue_reclamation_or_manual_repair_no_automatic_identity_enable",
    "role_change": "restore_only_current_difference_preserve_common_access",
    "expiry": "never_restore_expired_authorization",
    "onboarding_rollback": "source_receipts_only_preserve_preexisting_assets",
}
