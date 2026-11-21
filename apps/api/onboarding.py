"""P5 HR-confirmed personnel and versioned department/job templates."""

from datetime import date
from typing import Literal

from core.graph.contracts import StrictModel
from core.graph.onboarding_p5 import visible_people, write_personnel, write_template
from fastapi import APIRouter, Request
from pydantic import Field, model_validator

from apps.api.approvals import ApprovalDep
from apps.api.assets import InventoryDep, checked
from apps.api.auth import SubjectDep

router = APIRouter(prefix="/v1/onboarding", tags=["onboarding"])


class PersonnelWrite(StrictModel):
    person_id: str = Field(min_length=1, max_length=100)
    display_name: str = Field(min_length=1, max_length=100)
    username: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")
    job_role: str = Field(min_length=1, max_length=50)
    employment_start: date
    employment_end: date
    expected_version: int = Field(ge=0)

    @model_validator(mode="after")
    def valid_dates(self):
        if self.employment_end < self.employment_start:
            raise ValueError("employment_end_before_start")
        return self


class TemplateWrite(StrictModel):
    department_id: str = Field(min_length=1, max_length=100)
    job_role: str = Field(min_length=1, max_length=50)
    repo_id: str = Field(min_length=1, max_length=100)
    project_id: str = Field(min_length=1, max_length=100)
    email_domain: str = Field(pattern=r"^[a-z0-9.-]+\.[a-z]{2,}$")
    permission: Literal["read", "write"] = "read"
    expected_version: int = Field(ge=0)


@router.get("/personnel")
async def personnel(subject: SubjectDep, service: ApprovalDep):
    return await visible_people(service, subject)


@router.put("/personnel")
async def confirm_personnel(body: PersonnelWrite, subject: SubjectDep, service: ApprovalDep):
    return await write_personnel(service, subject, body)


@router.put("/templates")
async def put_template(body: TemplateWrite, subject: SubjectDep, service: ApprovalDep):
    return await write_template(service, subject, body)


class RollbackPrepare(StrictModel):
    person_id: str | None = Field(default=None, min_length=1, max_length=100)


@router.post("/requests/{source_id}/rollback/prepare")
async def rollback_prepare(
    source_id: str,
    body: RollbackPrepare,
    request: Request,
    subject: SubjectDep,
    service: ApprovalDep,
    inventory: InventoryDep,
):
    from core.graph.onboarding_rollback import prepare_rollback

    return await checked(
        prepare_rollback(
            service,
            inventory,
            subject,
            source_id,
            request.headers["authorization"],
            person_id=body.person_id,
        )
    )
