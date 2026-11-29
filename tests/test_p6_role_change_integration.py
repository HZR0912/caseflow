"""Template-driven permission differences preserve identity and common assets."""

import pytest

from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p6_expiry_integration import source
from tests.test_p6_personnel_integration import confirm, detail, intake
from tests.test_stage_workflow_integration import choose

pytestmark = pytest.mark.integration
__all__ = ["closed", "opa_server"]


async def test_role_change_adjusts_only_actual_permission_difference(closed):
    c = closed
    _, permanent = await source(c)
    response = await c["client"].put(
        "/v1/onboarding/templates",
        headers=auth("hr"),
        json=dict(
            department_id="front",
            job_role="senior_engineer",
            repo_id=c["refs"]["front", "repo_id"],
            project_id=c["refs"]["front", "project_id"],
            email_domain="example.com",
            permission="write",
            expected_version=0,
        ),
    )
    assert response.status_code == 200, response.text
    row = await confirm(
        c,
        await intake(
            c, mode="role_change", target_department_id="front", target_job_role="senior_engineer"
        ),
    )
    before = c["store"].snapshot(c["tenant"])
    await c["jobs"].run("personnel:" + row["id"])
    row = await detail(c, row)
    assert row["reason"] is None, row
    assert row["status"] == "waiting_handover_review", row
    selected = [d for d in row["checklist"] if d["reason"] == "code.adjust_permission"]
    assert len(selected) == 1
    response = await c["client"].post(
        f"/v1/personnel/requests/{row['id']}/handover-review",
        headers=auth("lead"),
        json=dict(
            expected_version=row["version"],
            reason="Source and same-department role change",
            failure_policy="manual_receipt_bound_restore_preserve_common",
        ),
    )
    assert response.status_code == 200, response.text
    await c["jobs"].run("personnel:" + row["id"])
    row = await detail(c, row)
    assert row["reason"] is None, row
    assert row["execution"] and row["execution"]["current_gate"] == "access", row
    response = await c["client"].get(
        "/v1/approval-requests/" + row["execution"]["id"], headers=auth("finance")
    )
    execution = response.json()
    assert c["store"].snapshot(c["tenant"]) == before
    assert (await choose(c, execution, "lead", "access")).status_code == 403
    assert (await choose(c, execution, "security", "access")).status_code == 200
    await c["jobs"].run(execution["id"])
    row = await detail(c, row)
    assert row["execution"]["status"] == "succeeded", row
    assert row["status"] == "completed", row
    after = c["store"].snapshot(c["tenant"])
    assert before["users"] == after["users"] and before["mailboxes"] == after["mailboxes"]
    assert before["tickets"] == after["tickets"] and before["orders"] == after["orders"]
    assert before["seats"] == after["seats"]
    assert before["members"][permanent] == after["members"][permanent]
    changed = [mid for mid in before["members"] if before["members"][mid] != after["members"][mid]]
    assert len(changed) == 1 and after["members"][changed[0]]["permission"] == "write"
    assert len(row["execution"]["effects"]) == 1
    async with c["service"].connection() as conn:
        record = await (
            await conn.execute(
                "SELECT job_role,version FROM hr_personnel_records "
                "WHERE tenant=%s AND person_id='emp'",
                (c["tenant"],),
            )
        ).fetchone()
    assert record == {"job_role": "senior_engineer", "version": 2}


async def test_cross_department_role_needs_destination_authority_before_first_write(closed):
    c = closed
    await source(c)
    row = await confirm(
        c,
        await intake(
            c, mode="role_change", target_department_id="back", target_job_role="engineer"
        ),
    )
    before = c["store"].snapshot(c["tenant"])
    await c["jobs"].run("personnel:" + row["id"])
    result = await detail(c, row)
    assert result["status"] == "manual_required" and not result["execution"]
    assert result["reason"] == "role_change_template_unconfirmed"
    assert c["store"].snapshot(c["tenant"]) == before
