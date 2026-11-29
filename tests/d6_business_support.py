"""D6 assertions over original personnel approvals, effects, grant and receipt stores."""

from datetime import datetime
from uuid import uuid4

from tests.test_d2_assistant_integration import ok, post
from tests.test_p0_p1_http_closure import auth
from tests.test_p6_personnel_integration import confirm, detail
from tests.test_stage_workflow_integration import choose


async def submit_candidate(c, sid, proposal):
    conf = ok(
        await post(
            c,
            f"/{sid}/confirmations",
            dict(
                confirmation_key=str(uuid4()),
                expected_version=2,
                revision=1,
                proposal_digest=proposal["proposal_digest"],
            ),
            "hr",
        )
    )
    key = conf["confirmation_id"]
    result = ok(await post(c, f"/{sid}/submissions", dict(confirmation_id=key), "hr", key=key))
    return result["request_ref"]["id"]


async def original_reviews(c, pid, draft):
    row = await detail(c, {"id": pid}, "hr")
    row = await confirm(c, row, datetime.fromisoformat(draft["request"]["proposed_effective_at"]))
    await c["jobs"].run("personnel:" + pid)
    row = await detail(c, row, "hr")
    assert row["reason"] is None, row
    assert row["status"] == (
        "waiting_receivers" if row["required_recipients"] else "waiting_handover_review"
    ), row
    suggested = {
        r["system"] + "/" + r["resource_id"]: r
        for r in draft["request"].get("suggested_recipients", [])
    }
    assert set(row["required_recipients"]) == set(suggested), (row, draft)
    if suggested:
        receivers = [
            {k: r[k] for k in ("system", "resource_id", "account_id")} for r in suggested.values()
        ]
        response = await c["client"].put(
            f"/v1/personnel/requests/{pid}/recipients",
            headers=auth("hr"),
            json=dict(expected_version=row["version"], recipients=receivers),
        )
        assert response.status_code == 200, response.text
        row = response.json()
        for resource_key, r in suggested.items():
            body = dict(
                expected_version=row["version"],
                resource_key=resource_key,
                account_id=r["account_id"],
            )
            denied = await c["client"].post(
                f"/v1/personnel/requests/{pid}/acceptance", headers=auth("hr"), json=body
            )
            assert denied.status_code == 403, denied.text
            response = await c["client"].post(
                f"/v1/personnel/requests/{pid}/acceptance", headers=auth(r["person_id"]), json=body
            )
            assert response.status_code == 200, response.text
    if draft["operation"] != "offboarding":
        for side, actor in (("source", "lead"), ("destination", "other")):
            response = await c["client"].post(
                f"/v1/personnel/requests/{pid}/department-review/{side}",
                headers=auth(actor),
                json=dict(expected_version=row["version"]),
            )
            assert response.status_code == 200, response.text
    response = await c["client"].post(
        f"/v1/personnel/requests/{pid}/handover-review",
        headers=auth("lead"),
        json=dict(
            expected_version=row["version"],
            reason="D6 independently reviewed observed scope",
            failure_policy="manual_receipt_bound_restore_preserve_common",
        ),
    )
    assert response.status_code == 200, response.text
    await c["jobs"].run("personnel:" + pid)
    return await detail(c, row, "hr")


async def execute(c, row):
    eid = row["execution"]["id"]
    for _ in range(5):
        response = await c["client"].get("/v1/approval-requests/" + eid, headers=auth("hr"))
        assert response.status_code == 200, response.text
        execution = response.json()
        if execution["status"] == "succeeded":
            break
        assert execution["status"] == "awaiting_approval", execution
        gate = execution["current_gate"]
        actor = dict(
            foundation="lead",
            access="security",
            finance="plain_finance",
            identity="limited",
            new_access="back_emp",
        )[gate]
        denied = await choose(c, execution, "hr", gate)
        assert denied.status_code in {403, 409}, denied.text
        response = await choose(c, execution, actor, gate)
        assert response.status_code == 200, response.text
        await c["jobs"].run(eid)
    final = await detail(c, row, "hr")
    assert final["execution"]["status"] == "succeeded", final
    return final


async def receipts(c, eid):
    async with c["service"].connection() as conn:
        rows = await (
            await conn.execute(
                "SELECT e.operation,e.resource_id,e.receipt_key,r.status_code "
                "FROM mockcorp_asset_effects e JOIN mockcorp_receipts r "
                "ON r.tenant=e.tenant AND r.key=e.receipt_key "
                "WHERE e.request_id=%s ORDER BY e.receipt_key",
                (eid,),
            )
        ).fetchall()
    assert rows and len({r["receipt_key"] for r in rows}) == len(rows)
    assert all(r["status_code"] in {200, 201} for r in rows)
    return rows
