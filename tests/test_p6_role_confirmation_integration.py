"""Role-only transitions and mode-specific HR facts use the real P6 API."""

from datetime import UTC, datetime, timedelta

import pytest

from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p6_expiry_integration import source
from tests.test_p6_personnel_integration import detail, intake

pytestmark = pytest.mark.integration
__all__ = ["closed", "opa_server"]


async def confirmation(c, row, status):
    return await c["client"].post(
        f"/v1/personnel/requests/{row['id']}/hr-confirmation",
        headers=auth("hr"),
        json=dict(
            expected_version=row["version"],
            effective_at=(datetime.now(UTC) - timedelta(minutes=1)).isoformat(),
            departure_type="resignation",
            employment_status=status,
        ),
    )


@pytest.mark.parametrize(
    ("mode", "status"),
    [("offboarding", "confirmed_active"), ("role_change", "confirmed_departing")],
)
async def test_hr_confirmation_rejects_inconsistent_personnel_mode(closed, mode, status):
    c = closed
    extra = (
        dict(target_department_id="front", target_job_role="engineer")
        if mode == "role_change"
        else {}
    )
    row = await intake(c, mode=mode, **extra)
    before = c["store"].snapshot(c["tenant"])
    response = await confirmation(c, row, status)
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "personnel_hr_status_conflicts_with_mode"
    current = await detail(c, row)
    assert current["status"] == "waiting_hr" and current["version"] == row["version"]
    assert current["execution"] is None
    assert c["store"].snapshot(c["tenant"]) == before


@pytest.mark.parametrize("change", [None, "template", "membership", "reviewer_revoked"])
async def test_role_with_identical_access_requires_review_then_preserves_all_resources(
    closed, change
):
    c = closed
    grant, _ = await source(c)
    response = await c["client"].put(
        "/v1/onboarding/templates",
        headers=auth("hr"),
        json=dict(
            department_id="front",
            job_role="parallel_engineer",
            repo_id=c["refs"]["front", "repo_id"],
            project_id=c["refs"]["front", "project_id"],
            email_domain="example.com",
            permission="read",
            expected_version=0,
        ),
    )
    assert response.status_code == 200, response.text
    row = await intake(
        c, mode="role_change", target_department_id="front", target_job_role="parallel_engineer"
    )
    response = await confirmation(c, row, "confirmed_active")
    assert response.status_code == 200, response.text
    row = response.json()
    before = c["store"].snapshot(c["tenant"])
    async with c["service"].connection() as conn:
        receipts = await (
            await conn.execute(
                "SELECT count(*) AS n FROM mockcorp_receipts WHERE tenant=%s", (c["tenant"],)
            )
        ).fetchone()
    await c["jobs"].run("personnel:" + row["id"])
    row = await detail(c, row)
    assert row["status"] == "waiting_handover_review" and row["reason"] is None, row
    assert row["execution"] is None and row["checklist"]
    assert all(i["destination"] == "retain" for i in row["checklist"])
    await c["jobs"].run("personnel:" + row["id"])
    assert (await detail(c, row))["status"] == "waiting_handover_review"
    response = await c["client"].post(
        f"/v1/personnel/requests/{row['id']}/handover-review",
        headers=auth("lead"),
        json=dict(
            expected_version=row["version"],
            reason="Independent same-department unchanged-access review",
            failure_policy="manual_receipt_bound_restore_preserve_common",
        ),
    )
    assert response.status_code == 200, response.text
    if change == "template":
        changed = await c["client"].put(
            "/v1/onboarding/templates",
            headers=auth("hr"),
            json=dict(
                department_id="front",
                job_role="parallel_engineer",
                repo_id=c["refs"]["front", "repo_id"],
                project_id=c["refs"]["front", "project_id"],
                email_domain="example.com",
                permission="write",
                expected_version=1,
            ),
        )
        assert changed.status_code == 200, changed.text
    elif change == "membership":
        from apps.mockcorp.service import MockCorp

        # Synthetic external supplier change after the manager reviewed old facts.
        changed = MockCorp(c["store"], c["store"].settings).execute(
            c["tenant"],
            "code.set_permission",
            dict(
                repo_id=c["refs"]["front", "repo_id"],
                user_id=grant["external_account_id"],
                permission="write",
            ),
            key="external-role-change",
            actor="seed:isolated-external-fault",
        )
        assert changed.status == 200, changed.body
        before = c["store"].snapshot(c["tenant"])
        async with c["service"].connection() as conn:
            receipts = await (
                await conn.execute(
                    "SELECT count(*) AS n FROM mockcorp_receipts WHERE tenant=%s", (c["tenant"],)
                )
            ).fetchone()
    elif change == "reviewer_revoked":
        directory = await c["client"].get("/v1/memory/organization", headers=auth("admin"))
        assert directory.status_code == 200, directory.text
        directory = directory.json()
        updated = await c["client"].put(
            "/v1/memory/organization",
            headers=auth("admin"),
            json=dict(
                expected_version=directory["version"],
                departments=directory["departments"],
                systems=directory["systems"],
                members=[
                    {**m, "is_lead": False} if m["id"] == "lead" else m
                    for m in directory["members"]
                ],
            ),
        )
        assert updated.status_code == 200, updated.text
    for _ in range(2):
        await c["jobs"].run("personnel:" + row["id"])
    result = await detail(c, row)
    assert result["execution"] is None, result
    if change:
        assert result["status"] == "manual_required", result
        if change == "reviewer_revoked":
            assert result["reason"] in {"subject_inactive", "personnel_manager_revoked"}, result
        else:
            assert result["reason"] == (
                "role_change_template_changed"
                if change == "template"
                else "role_change_common_resources_changed"
            ), result
    else:
        assert result["status"] == "completed", result
    assert c["store"].snapshot(c["tenant"]) == before
    async with c["service"].connection() as conn:
        after = await (
            await conn.execute(
                "SELECT count(*) AS n FROM mockcorp_receipts WHERE tenant=%s", (c["tenant"],)
            )
        ).fetchone()
        record = await (
            await conn.execute(
                "SELECT job_role,version FROM hr_personnel_records "
                "WHERE tenant=%s AND person_id='emp'",
                (c["tenant"],),
            )
        ).fetchone()
        effects = await (
            await conn.execute(
                "SELECT count(*) AS n FROM mockcorp_asset_effects WHERE tenant=%s", (c["tenant"],)
            )
        ).fetchone()
    assert after == receipts and effects["n"] == 0
    assert record == {
        "job_role": "engineer" if change else "parallel_engineer",
        "version": 1 if change else 2,
    }
    assert sum(e["status"] == "completed" for e in result["events"]) == (0 if change else 1)
    if change is None:
        repeated = await confirmation(c, result, "confirmed_active")
        assert repeated.status_code == 409, repeated.text
        assert (await detail(c, row))["status"] == "completed"
