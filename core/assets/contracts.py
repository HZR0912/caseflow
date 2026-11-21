"""Shared domain/HTTP/future-MCP inventory schemas."""

from datetime import datetime
from typing import Literal

from pydantic import Field, model_validator

from core.graph.contracts import StrictModel

System = Literal["identity", "code", "ticket", "money"]
SYSTEMS = ("identity", "code", "ticket", "money")
MappingStatus = Literal["confirmed", "confirmed_none", "missing_mapping", "conflicting_mapping"]


class SessionFact(StrictModel):
    id: str = Field(min_length=1, max_length=100)
    status: Literal["active", "revoked", "unknown"] = "unknown"
    issued_at: datetime | None = None
    expires_at: datetime | None = None
    issuer: Literal["mockcorp"] = "mockcorp"


class AccountWrite(StrictModel):
    system: System
    external_id: str = Field(min_length=1, max_length=100)
    department_id: str = Field(min_length=1, max_length=100)
    identity_user_id: str | None = Field(default=None, max_length=100)
    kind: Literal["personnel", "service", "emergency", "unknown"] = "unknown"
    protected: bool = True
    protection_reasons: list[str] = Field(default_factory=list, max_length=10)
    receive_eligible: bool | None = None
    sessions: list[SessionFact] = Field(default_factory=list, max_length=100)
    sessions_complete: bool = False
    expected_version: int = Field(ge=0)

    @model_validator(mode="after")
    def safety(self):
        if self.kind != "personnel":
            self.protected = True
        if self.system == "identity" and self.identity_user_id != self.external_id:
            raise ValueError("identity_account_must_reference_its_resource_id")
        if len({s.id for s in self.sessions}) != len(self.sessions):
            raise ValueError("duplicate_session")
        return self


class MappingWrite(StrictModel):
    system: System
    external_id: str = Field(min_length=1, max_length=100)
    person_id: str = Field(min_length=1, max_length=100)
    status: Literal["confirmed", "disputed", "retired"] = "confirmed"
    expected_version: int = Field(ge=0)


class CoverageWrite(StrictModel):
    person_id: str = Field(min_length=1, max_length=100)
    system: System
    status: Literal["confirmed_none", "unknown"]
    expected_version: int = Field(ge=0)


class RepoFacts(StrictModel):
    owner_account_ids: list[str] = Field(min_length=1, max_length=100)
    ownership_complete: bool
    responsibilities: dict[str, list[str]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def unique_owners(self):
        if len(set(self.owner_account_ids)) != len(self.owner_account_ids):
            raise ValueError("duplicate_owner_account")
        return self


class LicenseFacts(StrictModel):
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    cost_department_id: str = Field(min_length=1)
    subscription_id: str | None = None
    subscription_status: Literal["active", "cancelled", "expired", "unknown"] = "unknown"
    renewal: Literal["enabled", "disabled", "unknown"] = "unknown"
    next_charge_cents: int | None = Field(default=None, ge=0)
    next_charge_at: datetime | None = None
    costs_complete: bool = False

    @model_validator(mode="after")
    def known_costs(self):
        if self.costs_complete and (
            self.subscription_status == "unknown"
            or self.renewal == "unknown"
            or (
                self.renewal == "enabled"
                and (self.next_charge_cents is None or self.next_charge_at is None)
            )
        ):
            raise ValueError("complete_costs_require_subscription_and_charge_facts")
        return self


class MetadataWrite(StrictModel):
    system: Literal["code", "money"]
    resource_id: str = Field(min_length=1, max_length=100)
    department_id: str = Field(min_length=1, max_length=100)
    expected_version: int = Field(ge=0)
    facts: RepoFacts | LicenseFacts

    @model_validator(mode="after")
    def matching_facts(self):
        if (self.system == "code") != isinstance(self.facts, RepoFacts):
            raise ValueError("metadata_schema_mismatch")
        return self


class InventoryRequest(StrictModel):
    person_id: str = Field(min_length=1, max_length=100)
    page_size: int = Field(default=50, ge=1, le=100)


class InventoryPageRequest(StrictModel):
    person_id: str = Field(min_length=1, max_length=100)
    system: System
    page_size: int = Field(ge=1, le=100)
    cursor: str | None = Field(default=None, max_length=4096)


class SystemScope(StrictModel):
    allowed: bool
    mapping_status: MappingStatus
    coverage_version: int = 0
    accounts: list[dict]
    resource_ids: list[str]


class InventoryScope(StrictModel):
    tenant: str
    person_id: str
    department_id: str
    subject_digest: str
    organization_version: int
    financial_feedback: bool
    systems: dict[System, SystemScope]


class AssetResource(StrictModel):
    id: str
    system: System
    resource_type: str
    version: str
    observed_at: datetime
    source: str = "mockcorp"
    protected: bool
    protection_reasons: list[str]
    unknown_reasons: list[str]
    facts: dict


class InventoryPage(StrictModel):
    system: System
    person_id: str
    scope_digest: str
    observed_at: datetime
    version: str
    offset: int = Field(ge=0)
    total: int = Field(ge=0)
    items: list[AssetResource]
    next_cursor: str | None
    complete: bool
    mapping_status: MappingStatus
    unknown_reasons: list[str]


class InventoryFailure(StrictModel):
    code: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    retryable: bool
    source: Literal["mockcorp", "inventory_service"] = "inventory_service"


class SystemInventory(StrictModel):
    system: System
    status: str = "collecting"
    complete: bool = False
    items: list[AssetResource] = Field(default_factory=list)
    pages: int = 0
    version: str | None = None
    observed_at: datetime | None = None
    next_cursor: str | None = None
    unknown_reasons: list[str] = Field(default_factory=list)
    error: InventoryFailure | None = None


class InventorySnapshot(StrictModel):
    id: str
    tenant: str
    person_id: str
    actor: str
    status: Literal["collecting", "complete", "partial"]
    scope_digest: str
    systems: dict[System, SystemInventory]
    complete: bool = False
    usable_for_destructive_execution: Literal[False] = False
    consistency: Literal["per_system_observations"] = "per_system_observations"
    created_at: datetime
    updated_at: datetime
