"""R2: stopped P5 onboarding returns under the original gate authority."""

from uuid import uuid4

import pytest
from psycopg.types.json import Jsonb

from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p5_onboarding_integration import business_today, decide, p5_body, submit
from tests.test_p5_onboarding_rollback_integration import failed_onboarding

pytestmark = pytest.mark.integration
__all__ = ["closed", "opa_server"]


async def source_state(c, request_id):
    async with c["service"].connection() as conn:
        result = {}
        for table, column in (
            ("approval_requests", "id"),
            ("approval_gates", "request_id"),
            ("execution_runs", "request_id"),
            ("background_jobs", "request_id"),
            ("workflow_events", "request_id"),
            ("audit_events", "request_id"),
        ):
            result[table] = await (
                await conn.execute(f"SELECT * FROM {table} WHERE {column}=%s", (request_id,))
            ).fetchall()
        result["corrections"] = await (
            await conn.execute(
                "SELECT * FROM workspace_corrections WHERE tenant=%s ORDER BY id", (c["tenant"],)
            )
        ).fetchall()
        result["receipts"] = await (
            await conn.execute(
                "SELECT * FROM mockcorp_receipts WHERE tenant=%s ORDER BY key", (c["tenant"],)
            )
        ).fetchall()
    return result


def correction_body(row):
    return {
        "operation_key": str(uuid4()),
        "source_version": row["plan_hash"],
        "gate_id": "foundation",
        "reason": "修正邮箱配置，保留已开通账号",
        "fields": ["text"],
    }


async def return_for_correction(c, row, actor="lead", *, body=None):
    return await c["client"].post(
        f"/v1/approval-requests/{row['id']}/return-for-correction",
        headers=auth(actor),
        json=body or correction_body(row),
    )


async def test_blocked_onboarding_returns_and_completes_only_remaining_steps(closed):
    c = closed
    row, user_id, _ = await failed_onboarding(c)
    path = f"/v1/approval-requests/{row['id']}"
    before = await source_state(c, row["id"])
    supplier_before = c["store"].snapshot(c["tenant"])
    assert before["corrections"] == []
    for actor in ("emp", "lead", "security"):
        response = await c["client"].get(path, headers=auth(actor))
        assert response.status_code == 200, response.text
        detail = response.json()
        assert detail["snapshot"]["onboarding_p5"]
        assert not detail["snapshot"].get("procurement")
        assert detail["status"] == "blocked"
        assert detail["current_gate"] == "foundation"
        assert detail["can_return_correction"] is (actor == "lead")

    steps = detail["execution"]["steps"]
    assert [(s["step_id"], s["status"]) for s in steps] == [
        ("p1_user", "succeeded"),
        ("p1_mail", "compensation_required"),
        ("p1_ticket", "not_started"),
        ("p1_invite", "not_started"),
    ]
    assert all(not step.get("outcome_unknown") for step in steps)
    foundation = next(g for g in detail["gates"] if g["gate_id"] == "foundation")
    assert foundation["decision"]["actor"] == "lead"
    assert foundation["decision"]["decision"] == "approve"
    assert supplier_before["users"][user_id]["active"] is True

    # finance also holds the same-department team_lead role, but did not sign.
    for actor in ("emp", "security", "other", "finance"):
        response = await return_for_correction(c, row, actor)
        assert response.status_code in {403, 404}, response.text

    ordinary = await c["client"].post(
        "/v1/plans/preview",
        headers=auth("emp"),
        json={
            "text": "请为我办理入职账号、邮箱和代码访问",
            "today": business_today().isoformat(),
            "target_person_ids": ["emp"],
            "facts": {},
        },
    )
    assert ordinary.status_code == 409, ordinary.text
    assert ordinary.json() == {"detail": "onboarding_existing_identity_requires_reconciliation"}
    assert await source_state(c, row["id"]) == before
    assert c["store"].snapshot(c["tenant"]) == supplier_before

    body = correction_body(row)
    response = await return_for_correction(c, row, body=body)
    assert response.status_code == 200, response.text
    cid = response.json()["correction"]["id"]
    replay = await return_for_correction(c, row, body=body)
    assert replay.status_code == 200 and replay.json()["correction"]["id"] == cid
    second = await return_for_correction(c, row)
    assert second.status_code == 409, second.text
    assert second.json()["detail"] == "correction_already_requested"
    after_return = await source_state(c, row["id"])
    assert after_return["approval_requests"] == before["approval_requests"]
    assert after_return["execution_runs"] == before["execution_runs"]
    assert len(after_return["corrections"]) == 1
    assert after_return["background_jobs"][0]["status"] == "queued"
    assert any(e["status"] == "returned_for_correction" for e in after_return["workflow_events"])
    assert all(
        g["revoked_at"] for g in after_return["approval_gates"] if g["status"] != "completed"
    )
    returned_detail = (await c["client"].get(path, headers=auth("lead"))).json()
    assert returned_detail["status"] == "blocked"
    assert returned_detail["can_return_correction"] is False
    await c["jobs"].run(row["id"])
    assert c["store"].snapshot(c["tenant"]) == supplier_before

    # Correct the remaining mailbox input via the existing authorized APIs.
    organization = (await c["client"].get("/v1/memory/organization", headers=auth("admin"))).json()
    organization["expected_version"] = organization.pop("version")
    organization["systems"].append(
        {
            "department_id": "front",
            "kind": "email_domain",
            "resource_id": "r2.example.com",
            "owner_id": "lead",
            "is_default": False,
        }
    )
    updated = await c["client"].put(
        "/v1/memory/organization", headers=auth("admin"), json=organization
    )
    assert updated.status_code == 200, updated.text
    updated = await c["client"].put(
        "/v1/onboarding/templates",
        headers=auth("hr"),
        json={
            "department_id": "front",
            "job_role": "engineer",
            "repo_id": c["refs"]["front", "repo_id"],
            "project_id": c["refs"]["front", "project_id"],
            "email_domain": "r2.example.com",
            "permission": "read",
            "expected_version": 1,
        },
    )
    assert updated.status_code == 200, updated.text
    headers = {**auth("emp"), "Correction-Id": cid}
    request = {
        "text": "保留已开通账号，按已确认邮箱域继续办理入职邮箱和代码访问",
        "today": business_today().isoformat(),
        "target_person_ids": ["emp"],
        "facts": {},
    }
    preview = await c["client"].post("/v1/plans/preview", headers=headers, json=request)
    assert preview.status_code == 200, preview.text
    preview = preview.json()
    remaining = preview["plan"]["steps"]
    assert {s["id"] for s in remaining} == {"p1_mail", "p1_ticket", "p1_invite"}
    for step in remaining:
        argument = "assignee_id" if step["id"] == "p1_ticket" else "user_id"
        assert step["arguments"][argument] == user_id
    assert c["store"].snapshot(c["tenant"]) == supplier_before
    child = await c["client"].post(
        "/v1/approval-requests",
        headers={**headers, "Idempotency-Key": str(uuid4())},
        json={
            **request,
            "auto_execute": True,
            "confirmed_plan_digest": preview["confirmation_digest"],
            "auto_confirmation": preview["auto_confirmation"],
        },
    )
    assert child.status_code == 200, child.text
    child = child.json()
    assert child["id"] != row["id"]
    assert all(not g["decision"] for g in child["gates"])
    assert (await decide(c, child, "lead", "foundation")).status_code == 200
    await c["jobs"].run(child["id"])
    final = (
        await c["client"].get("/v1/approval-requests/" + child["id"], headers=auth("emp"))
    ).json()
    assert final["status"] == "succeeded", final
    assert [s["step_id"] for s in final["execution"]["steps"]] == [
        "p1_mail",
        "p1_ticket",
        "p1_invite",
    ]
    supplier_after = c["store"].snapshot(c["tenant"])
    assert supplier_after["users"] == supplier_before["users"]
    assert supplier_after["users"][user_id]["active"] is True
    assert len(supplier_after["mailboxes"]) == 2
    assert len(supplier_after["tickets"]) == len(supplier_after["members"]) == 1
    user_calls = [
        e
        for e in c["store"].oplog(c["tenant"], limit=500)["items"]
        if e["operation"] == "identity.create_user" and not e["dry_run"]
    ]
    assert len(user_calls) == 2  # unrelated seed plus the retained original account


@pytest.mark.parametrize("unknown", ["outcome_unknown", "running", "partial_success"])
async def test_unknown_onboarding_result_rejects_return_without_effects(closed, unknown):
    c = closed
    row, _, _ = await failed_onboarding(c)
    async with c["service"].connection() as conn:
        saved = await (
            await conn.execute(
                "SELECT journal FROM execution_runs WHERE request_id=%s", (row["id"],)
            )
        ).fetchone()
        journal = saved["journal"]
        entry = next(s for s in journal["steps"] if s["step_id"] == "p1_mail")
        if unknown == "outcome_unknown":
            entry["outcome_unknown"] = True
        else:
            entry["status"] = unknown
        await conn.execute(
            "UPDATE execution_runs SET journal=%s WHERE request_id=%s", (Jsonb(journal), row["id"])
        )
    before = await source_state(c, row["id"])
    supplier_before = c["store"].snapshot(c["tenant"])
    response = await return_for_correction(c, row)
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "onboarding_original_receipt_reconciliation_required"
    assert await source_state(c, row["id"]) == before
    assert c["store"].snapshot(c["tenant"]) == supplier_before


@pytest.mark.parametrize("status", ["cancelled", "expired"])
async def test_cancelled_and_expired_onboarding_can_be_returned_by_original_signer(closed, status):
    c = closed
    body, _ = await p5_body(c)
    row = await submit(c, body)
    assert (await decide(c, row, "lead", "foundation")).status_code == 200
    if status == "cancelled":
        cancelled = await c["client"].post(
            f"/v1/approval-requests/{row['id']}/cancel", headers=auth("emp")
        )
        assert cancelled.status_code == 200, cancelled.text
    else:
        # Advance only this isolated fixture's gate deadline; the real worker
        # performs the expiry transition before attempting any supplier write.
        async with c["service"].connection() as conn:
            await conn.execute(
                "UPDATE approval_gates SET expires_at=now()-interval '1 second' "
                "WHERE request_id=%s AND gate_id='foundation'",
                (row["id"],),
            )
    await c["jobs"].run(row["id"])
    detail = (
        await c["client"].get(f"/v1/approval-requests/{row['id']}", headers=auth("lead"))
    ).json()
    assert detail["status"] == status, detail
    assert detail["can_return_correction"] is True
    before = c["store"].snapshot(c["tenant"])
    returned = await return_for_correction(c, row)
    assert returned.status_code == 200, returned.text
    await c["jobs"].run(row["id"])
    assert c["store"].snapshot(c["tenant"]) == before
