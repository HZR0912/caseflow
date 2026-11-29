"""Remaining onboarding uses original receipts, real PG/OPA and supplier operations."""

import asyncio
from uuid import uuid4

import pytest

from tests.test_p0_p1_http_closure import auth, closed, opa_server  # noqa: F401
from tests.test_p5_onboarding_integration import (
    business_today,
    decide,
    prepare_person,
    prepare_template,
    submit,
)

pytestmark = pytest.mark.integration


async def returned_partial(c):
    await prepare_template(c, permission="write")
    await prepare_person(c, "emp", username="p8_continuation")
    body = dict(
        text="请为我办理入职账号、邮箱和写入代码权限",
        today=business_today().isoformat(),
        target_person_ids=["emp"],
        facts={},
    )
    preview = await c["client"].post("/v1/plans/preview", headers=auth("emp"), json=body)
    assert preview.status_code == 200, preview.text
    row = await submit(
        c,
        {
            **body,
            "auto_execute": True,
            "confirmed_plan_digest": preview.json()["confirmation_digest"],
            "auto_confirmation": preview.json()["auto_confirmation"],
        },
    )
    assert (await decide(c, row, "lead", "foundation")).status_code == 200
    await c["jobs"].run(row["id"])
    state = c["store"].snapshot(c["tenant"])
    assert len(state["users"]) == len(state["mailboxes"]) == len(state["tickets"]) == 1
    assert not state["members"]
    returned = await c["client"].post(
        f"/v1/approval-requests/{row['id']}/return-for-correction",
        headers=auth("security"),
        json=dict(
            operation_key=str(uuid4()),
            source_version=row["plan_hash"],
            gate_id="access",
            reason="补充写入用途，保留已开通账号和邮箱",
            fields=["text"],
        ),
    )
    assert returned.status_code == 200, returned.text
    await c["jobs"].run(row["id"])
    cid = returned.json()["correction"]["id"]
    body["text"] = "补充研发职责，办理剩余代码写入权限，保留已开通账号邮箱"
    return row, cid, body, state


async def fresh(c, cid, body):
    preview = await c["client"].post(
        "/v1/plans/preview", headers={**auth("emp"), "Correction-Id": cid}, json=body
    )
    assert preview.status_code == 200, preview.text
    assert preview.json()["status"] == "awaiting_approval", preview.text
    assert [s["id"] for s in preview.json()["plan"]["steps"]] == ["p1_invite"]
    return {
        **body,
        "auto_execute": True,
        "confirmed_plan_digest": preview.json()["confirmation_digest"],
        "auto_confirmation": preview.json()["auto_confirmation"],
    }


async def test_partial_onboarding_reapproves_only_remaining_access(closed):  # noqa: F811
    c = closed
    parent, cid, body, before = await returned_partial(c)
    body = await fresh(c, cid, body)
    async with c["service"].connection() as conn:
        original = await (
            await conn.execute(
                "SELECT input_hash,plan_hash,execution_payload FROM approval_requests WHERE id=%s",
                (parent["id"],),
            )
        ).fetchone()
        old_receipts = await (
            await conn.execute(
                "SELECT key,fingerprint,response FROM mockcorp_receipts "
                "WHERE tenant=%s ORDER BY key",
                (c["tenant"],),
            )
        ).fetchall()
    headers = {**auth("emp"), "Idempotency-Key": str(uuid4()), "Correction-Id": cid}
    response = await c["client"].post("/v1/approval-requests", headers=headers, json=body)
    assert response.status_code == 200, response.text
    child = response.json()
    assert child["id"] != parent["id"]
    assert child["gates"][0]["contract"]["confirmation_only"] is True
    assert all(not g["decision"] for g in child["gates"])
    assert c["store"].snapshot(c["tenant"]) == before
    assert (await decide(c, child, "lead", "foundation")).status_code == 200
    await c["jobs"].run(child["id"])
    assert c["store"].snapshot(c["tenant"]) == before
    assert (await decide(c, child, "security", "access")).status_code == 200
    await c["jobs"].run(child["id"])
    detail = await c["client"].get("/v1/approval-requests/" + child["id"], headers=auth("emp"))
    assert detail.status_code == 200, detail.text
    assert detail.json()["status"] == "succeeded", detail.text
    for actor in ("emp", "lead", "security"):
        projected = await c["client"].get(
            "/v1/approval-requests/" + child["id"], headers=auth(actor)
        )
        assert projected.status_code == 200, projected.text
        values = projected.json()["business_changes"]
        assert any(
            v["basis"] == "receipt"
            and v["label"] == "权限"
            and v["before"] == "不存在"
            and v["after"] == "读写"
            for v in values
        ), values
        assert all(
            set(v) == {"step_id", "basis", "status", "field", "label", "before", "after"}
            for v in values
        )
    after = c["store"].snapshot(c["tenant"])
    assert len(after["members"]) == 1
    for collection in (
        "users",
        "mailboxes",
        "tickets",
        "orders",
        "seats",
        "refunds",
        "balance_cents",
    ):
        assert after[collection] == before[collection]
    replays = await asyncio.gather(
        *[c["client"].post("/v1/approval-requests", headers=headers, json=body) for _ in range(2)]
    )
    assert all(r.status_code == 200 and r.json()["id"] == child["id"] for r in replays), [
        (r.status_code, r.text) for r in replays
    ]
    conflict = await c["client"].post(
        "/v1/approval-requests", headers={**headers, "Idempotency-Key": str(uuid4())}, json=body
    )
    assert conflict.status_code == 409, conflict.text
    async with c["service"].connection() as conn:
        assert (
            await (
                await conn.execute(
                    "SELECT input_hash,plan_hash,execution_payload FROM approval_requests "
                    "WHERE id=%s",
                    (parent["id"],),
                )
            ).fetchone()
            == original
        )
        receipts = await (
            await conn.execute(
                "SELECT key,fingerprint,response FROM mockcorp_receipts "
                "WHERE tenant=%s ORDER BY key",
                (c["tenant"],),
            )
        ).fetchall()
        assert len(receipts) == len(old_receipts) + 1
        assert all(r in receipts for r in old_receipts)
        grants = await (
            await conn.execute(
                "SELECT source_receipt_key FROM onboarding_temporary_grants WHERE request_id=%s",
                (child["id"],),
            )
        ).fetchall()
        assert len(grants) == 1
        assert grants[0]["source_receipt_key"] in {
            r["key"] for r in receipts if r not in old_receipts
        }
    assert c["store"].snapshot(c["tenant"]) == after


async def test_existing_identity_requires_exact_correction_and_current_requester(closed):  # noqa: F811
    c = closed
    _, cid, body, before = await returned_partial(c)
    ordinary = await c["client"].post("/v1/plans/preview", headers=auth("emp"), json=body)
    assert ordinary.status_code == 409 and ordinary.json()["detail"] == (
        "onboarding_existing_identity_requires_reconciliation"
    )
    for actor in ("lead", "hr", "other"):
        response = await c["client"].post(
            "/v1/plans/preview", headers={**auth(actor), "Correction-Id": cid}, json=body
        )
        assert response.status_code == 403, response.text
    wrong_target = await c["client"].post(
        "/v1/plans/preview",
        headers={**auth("emp"), "Correction-Id": cid},
        json={**body, "target_person_ids": ["peer"]},
    )
    assert wrong_target.status_code == 409, wrong_target.text
    await fresh(c, cid, body)
    from tests.test_p0_p1_http_closure import set_inactive

    await set_inactive(c, "emp")
    revoked = await c["client"].post(
        "/v1/plans/preview", headers={**auth("emp"), "Correction-Id": cid}, json=body
    )
    assert revoked.status_code == 403, revoked.text
    assert c["store"].snapshot(c["tenant"]) == before


async def test_second_return_preserves_original_identity_receipts(closed):  # noqa: F811
    c = closed
    parent, cid, body, before = await returned_partial(c)
    for generation in range(2):
        confirmed = await fresh(c, cid, body)
        created = await c["client"].post(
            "/v1/approval-requests",
            json=confirmed,
            headers={**auth("emp"), "Idempotency-Key": str(uuid4()), "Correction-Id": cid},
        )
        assert created.status_code == 200, created.text
        child = created.json()
        assert (await decide(c, child, "lead", "foundation")).status_code == 200
        await c["jobs"].run(child["id"])
        assert c["store"].snapshot(c["tenant"]) == before
        if generation == 0:
            returned = await c["client"].post(
                f"/v1/approval-requests/{child['id']}/return-for-correction",
                headers=auth("security"),
                json=dict(
                    operation_key=str(uuid4()),
                    source_version=child["plan_hash"],
                    gate_id="access",
                    reason="再次明确使用期限",
                    fields=["text"],
                ),
            )
            assert returned.status_code == 200, returned.text
            await c["jobs"].run(child["id"])
            cid = returned.json()["correction"]["id"]
            body["text"] += "；在已确认任期内使用"
    assert (await decide(c, child, "security", "access")).status_code == 200
    await c["jobs"].run(child["id"])
    final = (
        await c["client"].get("/v1/approval-requests/" + child["id"], headers=auth("emp"))
    ).json()
    assert final["status"] == "succeeded", final
    assert (
        final["snapshot"]["onboarding_p5"]["continuation"]["ancestor"]["source_id"] == parent["id"]
    )
    after = c["store"].snapshot(c["tenant"])
    assert len(after["members"]) == 1
    for collection in ("users", "mailboxes", "tickets", "orders", "seats", "balance_cents"):
        assert after[collection] == before[collection]
    assert len(final["execution"]["steps"]) == 1
