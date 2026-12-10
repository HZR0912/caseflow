"""Seed the company roster once in the disposable procurement demo fixture."""

import re
from datetime import datetime, timedelta
from secrets import token_hex
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from apps.api.auth import subject_from_credential
from apps.api.onboarding import PersonnelWrite
from apps.api.settings import AuthCredential
from apps.mockcorp.service import MockCorp
from core.assets.contracts import AccountWrite, MappingWrite
from core.assets.registry import AssetRegistry
from core.graph.onboarding_p5 import write_personnel
from core.memory.models import OrganizationWrite
from core.memory.organization import OrganizationService
from core.memory.service import MemoryService

PEOPLE = {
    "employee_01": ("林澈", "employee", "front"),
    "employee_02": ("周宁", "employee", "front"),
    "hr_01": ("许岚", "hr", "front"),
    "manager_01": ("陈衡", "manager", "front"),
    "employee_03": ("方言", "employee", "back"),
    "employee_04": ("沈禾", "employee", "back"),
    "hr_02": ("苏晴", "hr", "back"),
    "manager_02": ("顾远", "manager", "back"),
    "senior_manager_01": ("何峻", "senior_manager", "company"),
    "finance_01": ("唐静", "finance", "company"),
}
MANAGERS = {"front": "manager_01", "back": "manager_02"}
SENIOR = "senior_manager_01"
FINANCE_LIMIT_CENTS = 2_000_000


def auth_role(group: str) -> str:
    return "team_lead" if group in {"manager", "senior_manager"} else group


async def prepare_company_directory(c) -> list[AuthCredential]:
    """Return the final credentials without installing them; the caller rotates tokens."""
    settings = c["holder"][0]
    service, store, tenant = c["service"], c["store"], c["tenant"]
    if (
        settings.env != "test"
        or not re.fullmatch(r"/caseflow_verify_[0-9a-f]{32}", urlsplit(service.url).path)
        or urlsplit(service.url) != urlsplit(store.url)
    ):
        raise ValueError("Company directory requires the disposable procurement fixture")

    roster = {
        actor: AuthCredential(
            # Placeholder digests have no known bearer token.
            token_sha256=token_hex(32),
            user_id=actor,
            role=auth_role(group),
            tenant=tenant,
            department_id=department,
            managed_departments=(
                list(MANAGERS)
                if group in {"senior_manager", "finance"}
                else [department]
                if group in {"hr", "manager"}
                else []
            ),
            capabilities=(
                ["procurement.approve_high_amount", "inventory.finance", "finance.preview_balance"]
                if group == "finance"
                else []
            ),
            approval_limit_cents=FINANCE_LIMIT_CENTS if group == "finance" else None,
        )
        for actor, (_, group, department) in PEOPLE.items()
    }
    subjects = c["subjects"]
    organization = OrganizationService(MemoryService(service))
    original = await organization.get(subjects["admin"])
    original["expected_version"] = original.pop("version")
    for department in original["departments"]:
        department["parent_id"] = "company"
    original["departments"].append({"id": "company", "name": "公司"})
    # Existing supplier mappings reference these four fixture members. Retain the
    # references without exposing the members or installing their old credentials.
    legacy_members = [
        {"id": row["id"], "department_id": row["department_id"], "active": False}
        for row in original["members"]
        if row["id"] in {"emp", "peer", "lead", "hr"}
    ]
    original["members"] = [
        {"id": "security", "department_id": "front", "manager_id": MANAGERS["front"]},
        *legacy_members,
        *[
            {
                "id": actor,
                "department_id": department,
                "manager_id": (
                    None
                    if actor == SENIOR
                    else SENIOR
                    if group in {"manager", "finance"}
                    else MANAGERS[department]
                ),
                "is_lead": group in {"manager", "senior_manager"},
            }
            for actor, (_, group, department) in PEOPLE.items()
        ],
    ]
    for system in original["systems"]:
        system["owner_id"] = MANAGERS[system["department_id"]]
    await organization.put(subjects["admin"], OrganizationWrite.model_validate(original))

    # Temporary seed scopes are used only by the registration services.
    security = subjects["security"]
    registrar = security.model_copy(update={"managed_departments": ("company",)})
    supplier = MockCorp(store, store.settings)
    registry = AssetRegistry(service)
    front_hr = subject_from_credential(roster["hr_01"])
    hr_by_department = {
        "front": front_hr,
        "back": subject_from_credential(roster["hr_02"]),
        "company": front_hr.model_copy(update={"managed_departments": ("company",)}),
    }
    start = datetime.now(ZoneInfo("Asia/Shanghai")).date() - timedelta(days=1)
    for actor, (name, group, department) in PEOPLE.items():
        username = f"proc_{actor}"
        reply = supplier.execute(
            tenant,
            "identity.create_user",
            {"display_name": name, "username": username},
            key=f"p7-user-{actor}",
            actor="seed:isolated-test",
        )
        if reply.status != 201:
            raise RuntimeError(f"Could not seed procurement identity for {actor}")
        identity = reply.body["result"]["id"]
        await registry.put(
            registrar,
            AccountWrite(
                system="money",
                external_id=identity,
                identity_user_id=identity,
                department_id=department,
                kind="personnel",
                protected=False,
                # Known ineligible, preserving the previous receiver restrictions.
                receive_eligible=False,
                expected_version=0,
            ),
        )
        await registry.put(
            registrar,
            MappingWrite(system="money", external_id=identity, person_id=actor, expected_version=0),
        )
        await write_personnel(
            service,
            hr_by_department[department],
            PersonnelWrite(
                person_id=actor,
                display_name=name,
                username=username,
                job_role="engineer" if group == "employee" else auth_role(group),
                employment_start=start,
                employment_end=start + timedelta(days=60),
                expected_version=0,
            ),
        )
    return [
        next(item for item in settings.auth_credentials if item.user_id == "service"),
        *roster.values(),
    ]
