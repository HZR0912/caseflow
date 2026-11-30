"""The chat-only department fact must not change the public people contract."""

from datetime import datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
import pytest
from core.errors import ApprovalError

from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p7_procurement_integration import procurement

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration
PEOPLE = "/v1/procurement/people"


async def test_department_employees_do_not_change_public_people(procurement):
    c = procurement
    expected = {
        "department_id": "front",
        "items": [
            {"id": person, "department_id": "front"} for person in ("emp", "hr", "lead", "peer")
        ],
    }
    public = await c["client"].get(PEOPLE, headers=auth("lead"))
    assert public.status_code == 200
    assert public.json() == expected

    versioned = await c["client"].get(
        PEOPLE, headers={**auth("lead"), "Include-Mapping-Version": "true"}
    )
    assert versioned.status_code == 200
    assert set(versioned.json()) == {"department_id", "items"}
    assert versioned.json()["department_id"] == "front"
    assert [
        {key: value for key, value in row.items() if key != "mapping_version"}
        for row in versioned.json()["items"]
    ] == expected["items"]
    assert all(len(row["mapping_version"]) == 64 for row in versioned.json()["items"])

    from apps.api.procurement import procurement_chat_directory

    for actor in ("lead", "hr"):
        assert await procurement_chat_directory(c["subjects"][actor], c["service"]) == {
            **expected,
            "department_employee_ids": ["emp", "peer"],
        }

    public = await c["client"].get(PEOPLE, headers=auth("emp"))
    assert public.status_code == 200
    assert public.json() == {"department_id": "front", "items": [expected["items"][0]]}
    assert await procurement_chat_directory(c["subjects"]["emp"], c["service"]) == {
        **public.json(),
        "department_employee_ids": None,
    }


def change_identity(c, actor, updates):
    settings = c["holder"][0]
    c["holder"][0] = settings.model_copy(
        update={
            "auth_credentials": [
                item if item.user_id != actor else item.model_copy(update=updates)
                for item in settings.auth_credentials
                if item.user_id != actor or updates is not None
            ]
        }
    )


async def expire_employment(c, person):
    today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    response = await c["client"].put(
        "/v1/onboarding/personnel",
        headers=auth("hr"),
        json={
            "person_id": person,
            "display_name": f"Directory {person}",
            "username": f"proc_{person}",
            "job_role": "engineer" if person != "hr" else "hr",
            "employment_start": (today - timedelta(days=90)).isoformat(),
            "employment_end": (today - timedelta(days=1)).isoformat(),
            "expected_version": 0,
        },
    )
    assert response.status_code == 200


async def test_employee_scope_reads_live_roles_and_dates_without_filtering_public_items(
    procurement,
):
    from apps.api.procurement import procurement_chat_directory

    c = procurement
    lead = c["subjects"]["lead"]
    service = c["service"]
    assert (await procurement_chat_directory(lead, service))["department_employee_ids"] == [
        "emp",
        "peer",
    ]

    await expire_employment(c, "emp")
    change_identity(c, "peer", {"roles": ["hr"]})
    public = await c["client"].get(PEOPLE, headers=auth("lead"))
    assert public.status_code == 200
    assert next(row for row in public.json()["items"] if row["id"] == "emp") == {
        "id": "emp",
        "department_id": "front",
        "display_name": "Directory emp",
    }
    assert await procurement_chat_directory(lead, service) == {
        **public.json(),
        "department_employee_ids": [],
    }
    with pytest.raises(ApprovalError, match="subject_inactive") as denied:
        await procurement_chat_directory(c["subjects"]["emp"], service)
    assert denied.value.status == 403

    change_identity(c, "lead", {"role": "employee"})
    assert await procurement_chat_directory(lead, service) == {
        "department_id": "front",
        "items": [{"id": "lead", "department_id": "front"}],
        "department_employee_ids": None,
    }
    change_identity(c, "lead", {"active": False})
    with pytest.raises(ApprovalError, match="subject_inactive") as denied:
        await procurement_chat_directory(lead, service)
    assert denied.value.status == 403


async def test_incomplete_roster_never_yields_partial_employee_ids(procurement):
    from apps.api.procurement import procurement_chat_directory

    c = procurement
    change_identity(c, "emp", None)
    public = await c["client"].get(PEOPLE, headers=auth("hr"))
    assert public.status_code == 200
    assert {row["id"] for row in public.json()["items"]} == {"emp", "hr", "lead", "peer"}
    assert await procurement_chat_directory(c["subjects"]["hr"], c["service"]) == {
        **public.json(),
        "department_employee_ids": None,
    }

    # An uncertain employee early in the roster must not mask requester expiry.
    await expire_employment(c, "hr")
    with pytest.raises(ApprovalError, match="subject_inactive") as denied:
        await procurement_chat_directory(c["subjects"]["hr"], c["service"])
    assert denied.value.status == 403


async def test_managing_other_departments_does_not_expand_own_employee_scope(procurement):
    from apps.api.auth import subject_from_credential
    from apps.api.procurement import procurement_chat_directory
    from scripts.procurement_company_directory import prepare_company_directory

    c = procurement
    credentials = await prepare_company_directory(c)
    c["holder"][0] = c["holder"][0].model_copy(update={"auth_credentials": credentials})
    subjects = {item.user_id: subject_from_credential(item) for item in credentials}
    service = c["service"]
    company = await procurement_chat_directory(subjects["senior_manager_01"], service)
    assert {row["id"] for row in company["items"] if row["department_id"] != "company"} == {
        "employee_01",
        "employee_02",
        "employee_03",
        "employee_04",
        "hr_01",
        "hr_02",
        "manager_01",
        "manager_02",
    }
    assert company["department_employee_ids"] == []
    front = await procurement_chat_directory(subjects["manager_01"], service)
    assert all(row["department_id"] == "front" for row in front["items"])
    assert front["department_employee_ids"] == ["employee_01", "employee_02"]


async def test_missing_money_mapping_after_transfer_never_yields_partial_ids(procurement):
    from apps.api.procurement import procurement_chat_directory

    c = procurement
    path = "/v1/memory/organization"
    headers = auth("admin")
    original = await c["client"].get(path, headers=headers)
    assert original.status_code == 200
    roster = original.json()
    roster["expected_version"] = roster.pop("version")
    moved = next(row for row in roster["members"] if row["id"] == "back_emp")
    moved.update(department_id="front", manager_id="lead")
    updated = await c["client"].put(path, headers=headers, json=roster)
    assert updated.status_code == 200

    public = await c["client"].get(PEOPLE, headers=auth("lead"))
    assert public.status_code == 200
    assert {row["id"] for row in public.json()["items"]} == {"emp", "hr", "lead", "peer"}
    assert await procurement_chat_directory(c["subjects"]["lead"], c["service"]) == {
        **public.json(),
        "department_employee_ids": None,
    }


async def test_policy_revocation_hides_scope_without_changing_people_visibility(procurement):
    from apps.api.procurement import procurement_chat_directory

    c = procurement
    lead = c["subjects"]["lead"]
    service = c["service"]
    assert (await procurement_chat_directory(lead, service))["department_employee_ids"] == [
        "emp",
        "peer",
    ]
    module = f"/v1/policies/department-directory-{uuid4().hex}"
    rule = f'''package caseflow.authz
import rego.v1
_hard_deny if {{
    input.action == "approval.create"
    input.user.tenant == "{c["tenant"]}"
    input.user.id == "lead"
}}
'''
    async with httpx.AsyncClient(base_url=c["holder"][0].opa_url, trust_env=False) as opa:
        installed = await opa.put(module, content=rule, headers={"Content-Type": "text/plain"})
        assert installed.status_code == 200
        try:
            public = await c["client"].get(PEOPLE, headers=auth("lead"))
            assert public.status_code == 200
            assert await procurement_chat_directory(lead, service) == {
                **public.json(),
                "department_employee_ids": None,
            }
        finally:
            removed = await opa.delete(module)
            assert removed.status_code == 200
