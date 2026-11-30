"""Check procurement routing through the same HTTP views and decisions as the workbench."""

import pytest
from core.memory.models import OrganizationWrite
from core.memory.organization import OrganizationService
from core.memory.service import MemoryService

from tests.test_p7_procurement_integration import (  # noqa: F401
    auth,
    closed,
    decide,
    drive,
    opa_server,
    procurement,
    submit,
)

pytestmark = pytest.mark.integration
APPROVALS = "/v1/approval-requests"


async def update_organization(c, *, managers=None, parents=None, departments=None):
    directory = OrganizationService(MemoryService(c["service"]))
    admin = c["subjects"]["admin"]
    data = await directory.get(admin)
    data["expected_version"] = data.pop("version")
    for member in data["members"]:
        if member["id"] in (managers or {}):
            member["manager_id"] = managers[member["id"]]
        if member["id"] in (departments or {}):
            member["department_id"] = departments[member["id"]]
    for department in data["departments"]:
        if department["id"] in (parents or {}):
            department["parent_id"] = parents[department["id"]]
    await directory.put(admin, OrganizationWrite.model_validate(data))


def update_credential(c, actor, **changes):
    settings = c["holder"][0]
    c["holder"][0] = settings.model_copy(
        update={
            "auth_credentials": [
                entry.model_copy(update=changes) if entry.user_id == actor else entry
                for entry in settings.auth_credentials
            ]
        }
    )


async def assert_route(c, request_id, actor, *, gate, candidates, can_decide):
    client = c["client"]
    listing = await client.get(APPROVALS, headers=auth(actor))
    viewed = await client.get(f"{APPROVALS}/{request_id}", headers=auth(actor))
    assert (listing.status_code, viewed.status_code) == (200, 200)
    listed = next(row for row in listing.json()["items"] if row["id"] == request_id)
    for row in (listed, viewed.json()):
        assert (row["current_gate"], row["candidate_ids"], row["can_decide"]) == (
            gate,
            candidates,
            can_decide,
        )
        expected = "awaiting_approval" if candidates else "pending_assignment"
        assert row["status"] == expected


async def test_only_direct_manager_can_decide_employee_purchase(procurement):  # noqa: F811
    c = procurement
    await update_organization(c, managers={"lead": "other"}, parents={"front": "back"})
    submitted = await submit(c, [("ci-seat", 1)], expected=5500)
    assert submitted.status_code == 200
    request_id, plan_hash = (submitted.json()[key] for key in ("request_id", "plan_hash"))
    await assert_route(
        c, request_id, "lead", gate="procurement", candidates=["lead"], can_decide=True
    )
    await assert_route(
        c, request_id, "other", gate="procurement", candidates=["lead"], can_decide=False
    )
    denied = await decide(c, request_id, plan_hash, "procurement", "other")
    assert denied.status_code == 403
    approved = await decide(c, request_id, plan_hash, "procurement", "lead")
    assert approved.status_code == 200


async def test_manager_self_purchase_reaches_explicit_cross_department_supervisor(
    procurement,  # noqa: F811
):
    c = procurement
    await update_organization(c, managers={"lead": "other"})
    submitted = await submit(c, [("ci-seat", 1)], expected=5500, who="lead")
    assert submitted.status_code == 200
    row = submitted.json()
    request_id, plan_hash = row["request_id"], row["plan_hash"]
    assert [gate["gate_id"] for gate in row["gates"]] == ["procurement"]
    await assert_route(
        c, request_id, "other", gate="procurement", candidates=["other"], can_decide=True
    )
    denied = await decide(c, request_id, plan_hash, "procurement", "lead")
    assert (denied.status_code, denied.json()) == (403, {"detail": "self_approval_forbidden"})

    employee = await submit(c, [("ci-seat", 1)], expected=5500)
    assert employee.status_code == 200
    employee_id = employee.json()["request_id"]
    listing = await c["client"].get(APPROVALS, headers=auth("other"))
    assert listing.status_code == 200
    assert employee_id not in {item["id"] for item in listing.json()["items"]}
    hidden = await c["client"].get(f"{APPROVALS}/{employee_id}", headers=auth("other"))
    assert (hidden.status_code, hidden.json()) == (404, {"detail": "approval_not_found"})
    skipped = await decide(c, employee_id, employee.json()["plan_hash"], "procurement", "other")
    assert (skipped.status_code, skipped.json()) == (404, {"detail": "approval_not_found"})

    approved = await decide(c, request_id, plan_hash, "procurement", "other")
    assert approved.status_code == 200
    assert await drive(c, request_id) == "succeeded"


@pytest.mark.parametrize("actor", ["lead", "other", "hr", "plain_finance"])
async def test_no_manager_for_specialist_or_lead_stays_unassigned(procurement, actor):  # noqa: F811
    c = procurement
    await update_organization(c, managers={actor: None}, parents={"front": "back"})
    submitted = await submit(c, [("ci-seat", 2)], expected=11000, who=actor)
    assert submitted.status_code == 200
    await assert_route(
        c,
        submitted.json()["request_id"],
        actor,
        gate="procurement",
        candidates=[],
        can_decide=False,
    )


async def test_employee_legacy_fallback_is_local_and_invalid_explicit_link_does_not_fall_back(
    procurement,  # noqa: F811
):
    c = procurement
    await update_organization(c, managers={"emp": None}, parents={"front": "back"})
    submitted = await submit(c, [("ci-seat", 1)], expected=5500)
    assert submitted.status_code == 200
    row = submitted.json()
    request_id = row["request_id"]
    await assert_route(
        c, request_id, "lead", gate="procurement", candidates=["lead"], can_decide=True
    )

    # The current explicit relationship is authoritative, even when it cannot be used.
    await update_organization(c, managers={"emp": "other"})
    await assert_route(c, request_id, "lead", gate="procurement", candidates=[], can_decide=False)
    assert (await decide(c, request_id, row["plan_hash"], "procurement", "lead")).status_code == 403


async def test_whole_order_requires_independent_finance_with_explicit_department_scope(
    procurement,  # noqa: F811
):
    c = procurement
    await update_organization(c, departments={"finance": "back"}, managers={"finance": "other"})
    update_credential(c, "finance", department_id="back", managed_departments=["front"])
    update_credential(
        c,
        "lead",
        roles=["finance"],
        capabilities=["procurement.approve_high_amount"],
        approval_limit_cents=559900,
    )

    # Each line is below the default threshold; the frozen order total exceeds it.
    submitted = await submit(c, [("design-seat", 1), ("observability-seat", 1)], expected=334900)
    assert submitted.status_code == 200
    assert [gate["gate_id"] for gate in submitted.json()["gates"]] == ["procurement"]
    submitted = await submit(c, [("design-seat", 1), ("observability-seat", 4)], expected=559900)
    assert submitted.status_code == 200
    row = submitted.json()
    request_id, plan_hash = row["request_id"], row["plan_hash"]
    assert row["gates"][1]["contract"]["candidate_scope"]["amount_cents"] == 559900
    await assert_route(
        c, request_id, "finance", gate="procurement", candidates=["lead"], can_decide=False
    )
    assert (await decide(c, request_id, plan_hash, "finance", "finance")).status_code == 409
    assert (await decide(c, request_id, plan_hash, "procurement", "lead")).status_code == 200
    assert await drive(c, request_id) == "awaiting_approval"
    await assert_route(
        c, request_id, "finance", gate="finance", candidates=["finance"], can_decide=True
    )
    for actor, reason in (
        ("lead", "duplicate_approver_forbidden"),
        ("limited", "approval_limit_exceeded"),
    ):
        refused = await decide(c, request_id, plan_hash, "finance", actor)
        assert (refused.status_code, refused.json()) == (403, {"detail": reason})

    update_credential(c, "finance", managed_departments=[])
    await assert_route(c, request_id, "emp", gate="finance", candidates=[], can_decide=False)
    refused = await decide(c, request_id, plan_hash, "finance", "finance")
    assert (refused.status_code, refused.json()) == (404, {"detail": "approval_not_found"})

    update_credential(c, "finance", managed_departments=["front"])
    assert (await decide(c, request_id, plan_hash, "finance", "finance")).status_code == 200


async def test_finance_requester_cannot_approve_own_finance_gate(procurement):  # noqa: F811
    c = procurement
    submitted = await submit(c, [("sandbox-seat", 2)], expected=999800, who="finance")
    assert submitted.status_code == 200
    row = submitted.json()
    request_id, plan_hash = row["request_id"], row["plan_hash"]
    await assert_route(
        c, request_id, "lead", gate="procurement", candidates=["lead"], can_decide=True
    )
    assert (await decide(c, request_id, plan_hash, "procurement", "lead")).status_code == 200
    assert await drive(c, request_id) == "pending_assignment"
    await assert_route(c, request_id, "finance", gate="finance", candidates=[], can_decide=False)
    denied = await decide(c, request_id, plan_hash, "finance", "finance")
    assert (denied.status_code, denied.json()) == (403, {"detail": "self_approval_forbidden"})
