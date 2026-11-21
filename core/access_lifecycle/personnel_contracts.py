"""Strict P6 inputs: client facts are proposals, never personnel authority."""

from typing import Literal

from pydantic import AwareDatetime, Field, model_validator

from core.access_lifecycle.contracts import Recipient
from core.graph.contracts import StrictModel


class PersonnelIntake(StrictModel):
    business_type: Literal["offboarding", "role_change"]
    target_person_id: str = Field(min_length=1, max_length=100)
    text: str = Field(default="", max_length=4000)
    proposed_effective_at: AwareDatetime
    departure_type: Literal["resignation", "termination", "contract_end"] = "resignation"
    target_department_id: str | None = Field(default=None, min_length=1, max_length=100)
    target_job_role: str | None = Field(default=None, min_length=1, max_length=50)
    auto_execute: Literal[True]
    temporary_access: bool = Field(default=False, exclude_if=lambda v: not v)
    access_expires_at: AwareDatetime | None = Field(default=None, exclude_if=lambda v: v is None)

    @model_validator(mode="after")
    def mode_fields(self):
        if self.temporary_access and (
            self.business_type != "role_change" or not self.access_expires_at
        ):
            raise ValueError("temporary_access_requires_role_scope_and_term")
        if self.access_expires_at and not self.temporary_access:
            raise ValueError("explicit_term_requires_temporary_access")
        if self.business_type == "role_change":
            if not self.target_department_id or not self.target_job_role:
                raise ValueError("role_change_destination_required")
        elif self.target_department_id or self.target_job_role:
            raise ValueError("offboarding_has_no_new_role")
        return self


class HRConfirmation(StrictModel):
    expected_version: int = Field(ge=1)
    effective_at: AwareDatetime
    departure_type: Literal["resignation", "termination", "contract_end"] = "resignation"
    employment_status: Literal["confirmed_active", "confirmed_departing"]


class RecipientAssignment(StrictModel):
    expected_version: int = Field(ge=1)
    recipients: list[Recipient] = Field(max_length=40)

    @model_validator(mode="after")
    def unique(self):
        if len({r.key() for r in self.recipients}) != len(self.recipients):
            raise ValueError("duplicate_recipient")
        return self


class Acceptance(StrictModel):
    expected_version: int = Field(ge=1)
    resource_key: str = Field(min_length=1, max_length=220)
    account_id: str = Field(min_length=1, max_length=100)


class HandoverReview(StrictModel):
    expected_version: int = Field(ge=1)
    reason: str = Field(min_length=1, max_length=500)
    failure_policy: Literal["manual_receipt_bound_restore_preserve_common"]


class RoleDepartmentReview(StrictModel):
    expected_version: int = Field(ge=1)


class PersonnelCancel(StrictModel):
    expected_version: int = Field(ge=1)
    reason: str = Field(min_length=1, max_length=500)


class ExpiryAuthorization(StrictModel):
    expected_version: int = Field(ge=1)


class GrantRenewal(StrictModel):
    expected_version: int = Field(ge=1)
    expires_at: AwareDatetime
    reason: str = Field(min_length=1, max_length=500)
