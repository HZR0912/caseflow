"""C6 read-only unfinished requests projection and endpoint tests."""

import re
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from apps.mockcorp.models import MockSettings
from apps.mockcorp.service import MockCorp
from core.errors import ApprovalError
from core.graph.onboarding_continuation import source as onboarding_source
from core.tools.gateway import ToolResult

from tests.test_asset_inventory_integration import assets
from tests.test_d2_assistant_integration import BASE, confirm, ok, post
from tests.test_d3_assistant_integration import new
from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p5_onboarding_integration import (
    business_today,
    decide,
    prepare_person,
    prepare_template,
    submit,
)
from tests.test_p7_procurement_integration import procurement, quote
from tests.test_p8_onboarding_continuation_integration import returned_partial

__all__ = ["assets", "closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration

UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
FORBIDDEN_TOKENS = (
    "p1_user",
    "p1_mail",
    "p1_ticket",
    "p1_invite",
    "order_1",
    "order_2",
    "bind_1_1",
    "foundation",
    "access",
    "procurement",
    "finance",
)


def _assert_no_internal_ids(item: dict) -> None:
    for field in ("label", "target"):
        val = str(item.get(field, ""))
        assert not UUID_RE.search(val), f"UUID leaked in {field}: {val}"
        for token in FORBIDDEN_TOKENS:
            assert token not in val, f"Internal token {token} leaked in {field}: {val}"
    for key in ("done", "remaining"):
        entries = item.get(key) or []
        text = " ".join(entries) if isinstance(entries, list) else str(entries)
        assert not UUID_RE.search(text), f"UUID leaked in {key}: {text}"
        for token in FORBIDDEN_TOKENS:
            assert token not in text, f"Internal token {token} leaked in {key}: {text}"


async def _db_snapshot(c):
    async with c["service"].connection() as conn:
        approvals = await (
            await conn.execute(
                "SELECT id,status,current_gate,plan_hash,created_at FROM approval_requests "
                "WHERE tenant=%s ORDER BY id",
                (c["tenant"],),
            )
        ).fetchall()
        corrections = await (
            await conn.execute(
                "SELECT * FROM workspace_corrections WHERE tenant=%s ORDER BY id",
                (c["tenant"],),
            )
        ).fetchall()
        personnel = await (
            await conn.execute(
                "SELECT * FROM personnel_requests WHERE tenant=%s ORDER BY id", (c["tenant"],)
            )
        ).fetchall()
        receipts = await (
            await conn.execute(
                "SELECT * FROM mockcorp_receipts WHERE tenant=%s ORDER BY key", (c["tenant"],)
            )
        ).fetchall()
        oplog = c["store"].oplog(c["tenant"], limit=500)["items"]
    return {
        "approvals": approvals,
        "corrections": corrections,
        "personnel": personnel,
        "receipts": receipts,
        "oplog": oplog,
        "store": c["store"].snapshot(c["tenant"]),
    }


async def _new_as(c, business: str, actor: str) -> str:
    return ok(
        await c["client"].post(
            BASE,
            json={"business_type": business},
            headers={**auth(actor), "Idempotency-Key": str(uuid4())},
        )
    )["id"]


async def _stale_correction(c, cid):
    async with c["service"].connection() as conn, conn.transaction():
        changed = await conn.execute(
            "UPDATE workspace_corrections SET source_version=%s "
            "WHERE tenant=%s AND id=%s AND result_id IS NULL",
            ("stale-fixture-version", c["tenant"], cid),
        )
        assert changed.rowcount == 1


async def _assert_returned_unverified(c, sid, source_id, cid, *, kind="approval"):
    before = await _db_snapshot(c)
    response = await c["client"].get(BASE + f"/{sid}/unfinished", headers=auth("emp"))
    assert await _db_snapshot(c) == before
    (item,) = ok(response)["items"]
    assert item["request_ref"] == {"kind": kind, "id": source_id}
    path = "requests" if kind == "approval" else "personnel"
    assert item["href"] == f"#/workspace/{path}/{source_id}"
    assert "correction_id" not in item and "retained_count" not in item
    assert cid not in response.text
    _assert_no_internal_ids(item)
    assert item["case"] == "returned_unverified"


async def test_unfinished_four_cases_filters_and_read_only_invariance(closed):
    c = closed
    resumable_row, resumable_cid, _, _ = await returned_partial(c)

    # Other user's request (`hr` submitting for `peer`) -> excluded from `emp`'s /unfinished.
    await prepare_person(c, "peer", username="c6_hr_other")
    other_body = dict(
        text="HR 发起其他同事入职",
        today=business_today().isoformat(),
        target_person_ids=["peer"],
        facts={},
    )
    p_other = await c["client"].post("/v1/plans/preview", headers=auth("hr"), json=other_body)
    assert p_other.status_code == 200, p_other.text
    other_row = await submit(
        c,
        {
            **other_body,
            "auto_execute": True,
            "confirmed_plan_digest": p_other.json()["confirmation_digest"],
            "auto_confirmation": p_other.json()["auto_confirmation"],
        },
        actor="hr",
    )

    sid = await new(c, "onboarding")
    before = await _db_snapshot(c)
    resp = await c["client"].get(BASE + f"/{sid}/unfinished", headers=auth("emp"))
    assert resp.status_code == 200, resp.text
    after = await _db_snapshot(c)
    assert after == before

    items = resp.json()["items"]
    assert len(items) == 1
    item = items[0]
    assert item["request_ref"] == {"kind": "approval", "id": resumable_row["id"]}
    assert item["case"] == "resumable"
    assert item["correction_id"] == resumable_cid
    assert item["retained_count"] == 3
    assert item["done"] == ["账号", "邮箱", "入职工单"]
    assert item["remaining"] == ["仓库权限"]
    assert item["href"] == f"#/workspace/requests/{resumable_row['id']}"
    assert item["state"] == "cancelled"
    _assert_no_internal_ids(item)
    assert not any(i["request_ref"]["id"] == other_row["id"] for i in items)


async def test_unfinished_returned_onboarding_with_stale_source(closed):
    c = closed
    original, cid, _, _ = await returned_partial(c)
    sid = await new(c, "onboarding")
    await _stale_correction(c, cid)
    async with c["service"].connection() as conn:
        with pytest.raises(ApprovalError, match="onboarding_continuation_source_invalid"):
            await onboarding_source(conn, c["service"].cipher, c["subjects"]["emp"], cid)
    await _assert_returned_unverified(c, sid, original["id"], cid)


async def test_unfinished_all_four_onboarding_cases_and_order(closed, monkeypatch):
    c = closed
    from core.tools.mcp_gateway import McpToolGateway

    await prepare_template(c, permission="write")
    async with c["service"].connection() as conn:
        for pid in ("u_done", "u_run", "u_need", "u_unk", "u_res", "u_other"):
            await conn.execute(
                "INSERT INTO org_members(tenant,id,department_id,manager_id,is_lead,active) "
                "VALUES(%s,%s,'front','lead',false,true) "
                "ON CONFLICT(tenant,id) DO UPDATE SET active=true",
                (c["tenant"], pid),
            )
    for pid in ("u_done", "u_run", "u_need", "u_unk", "u_res", "u_other"):
        await prepare_person(c, pid, username=f"c6_{pid}")

    async def make_req(pid: str, actor: str = "hr"):
        body = dict(
            text=f"为 {pid} 办理入职",
            today=business_today().isoformat(),
            target_person_ids=[pid],
            facts={},
        )
        p = await c["client"].post("/v1/plans/preview", headers=auth(actor), json=body)
        assert p.status_code == 200, p.text
        return await submit(
            c,
            {
                **body,
                "auto_execute": True,
                "confirmed_plan_digest": p.json()["confirmation_digest"],
                "auto_confirmation": p.json()["auto_confirmation"],
            },
            actor=actor,
        )

    # 1. succeeded -> must NOT appear
    r_done = await make_req("u_done")
    assert (await decide(c, r_done, "lead", "foundation")).status_code == 200
    await c["jobs"].run(r_done["id"])
    assert (await decide(c, r_done, "security", "access")).status_code == 200
    await c["jobs"].run(r_done["id"])
    done_detail = (
        await c["client"].get(f"/v1/approval-requests/{r_done['id']}", headers=auth("hr"))
    ).json()
    assert done_detail["status"] == "succeeded"

    # 2. needs_return: blocked at mailbox (user created, mailbox pre-seeded)
    r_need = await make_req("u_need")
    assert (await decide(c, r_need, "lead", "foundation")).status_code == 200
    supplier = MockCorp(c["store"], MockSettings(_env_file=None, code_seat_limit=1000))
    u = supplier.execute(
        c["tenant"],
        "identity.create_user",
        {"username": "pre_need_conflict", "display_name": "Conflict"},
        key="seed-c6-need-u",
        actor="seed:test",
    )
    assert u.status == 201
    m = supplier.execute(
        c["tenant"],
        "identity.create_mailbox",
        {"user_id": u.body["result"]["id"], "email": "c6_u_need@example.com"},
        key="seed-c6-need-m",
        actor="seed:test",
    )
    assert m.status == 201
    await c["jobs"].run(r_need["id"])
    assert (
        await c["client"].get(f"/v1/approval-requests/{r_need['id']}", headers=auth("hr"))
    ).json()["status"] == "blocked"

    # 3. resumable: returned_partial style (returned at access gate)
    r_res = await make_req("u_res")
    assert (await decide(c, r_res, "lead", "foundation")).status_code == 200
    await c["jobs"].run(r_res["id"])
    ret = await c["client"].post(
        f"/v1/approval-requests/{r_res['id']}/return-for-correction",
        headers=auth("security"),
        json=dict(
            operation_key=str(uuid4()),
            source_version=r_res["plan_hash"],
            gate_id="access",
            reason="补充写入说明",
            fields=["text"],
        ),
    )
    assert ret.status_code == 200, ret.text
    await c["jobs"].run(r_res["id"])
    res_cid = ret.json()["correction"]["id"]

    # 4. unknown: outcome_unknown step
    r_unk = await make_req("u_unk")
    assert (await decide(c, r_unk, "lead", "foundation")).status_code == 200
    orig_call = McpToolGateway.call

    async def fail_unknown(self, step, *args, **kwargs):
        if step.operation == "identity.create_mailbox":
            return ToolResult(
                status="human_required", code="invalid_success_receipt", outcome_unknown=True
            )
        return await orig_call(self, step, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(McpToolGateway, "call", fail_unknown)
        await c["jobs"].run(r_unk["id"])
    unk_detail = (
        await c["client"].get(f"/v1/approval-requests/{r_unk['id']}", headers=auth("hr"))
    ).json()
    assert any(s.get("outcome_unknown") for s in unk_detail["execution"]["steps"])

    # 5. running: awaiting_approval
    r_run = await make_req("u_run")

    # 6. other user's request (`lead` submits for `u_other`) -> excluded
    r_other = await make_req("u_other", actor="lead")

    sid = await _new_as(c, "onboarding", "hr")
    before = await _db_snapshot(c)
    resp = await c["client"].get(BASE + f"/{sid}/unfinished", headers=auth("hr"))
    assert resp.status_code == 200, resp.text
    after = await _db_snapshot(c)
    assert after == before

    items = resp.json()["items"]
    by_id = {i["request_ref"]["id"]: i for i in items}
    assert r_done["id"] not in by_id
    assert r_other["id"] not in by_id
    assert [i["request_ref"]["id"] for i in items] == [
        r_run["id"],
        r_unk["id"],
        r_res["id"],
        r_need["id"],
    ]

    assert by_id[r_run["id"]]["case"] == "running"
    assert "correction_id" not in by_id[r_run["id"]]
    assert by_id[r_unk["id"]]["case"] == "unknown"
    assert "correction_id" not in by_id[r_unk["id"]]
    assert by_id[r_res["id"]]["case"] == "resumable"
    assert by_id[r_res["id"]]["correction_id"] == res_cid
    assert by_id[r_res["id"]]["done"] == ["账号", "邮箱", "入职工单"]
    assert by_id[r_res["id"]]["remaining"] == ["仓库权限"]
    assert by_id[r_need["id"]]["case"] == "needs_return"
    assert "correction_id" not in by_id[r_need["id"]]
    assert by_id[r_need["id"]]["done"] == ["账号"]
    assert "邮箱" in by_id[r_need["id"]]["remaining"]
    for item in items:
        assert item["href"] == f"#/workspace/requests/{item['request_ref']['id']}"
        _assert_no_internal_ids(item)


async def test_unfinished_procurement_and_onboarding_procurement(procurement):
    c = procurement
    await prepare_template(c, permission="read")
    await prepare_person(c, "emp", username="c6_onb_proc")
    q1 = (await quote(c, "ci-seat", 1)).json()
    q2 = (await quote(c, "sandbox-seat", 1)).json()

    # 1. onboarding_procurement (awaiting_approval) -> must show in onboarding, NOT procurement
    onb_body = dict(
        text="入职带采购",
        today=business_today().isoformat(),
        target_person_ids=["emp"],
        facts={},
        procurement={
            "purpose": "入职带采购",
            "lines": [{"item_id": "ci-seat", "quantity": 1, "quote": q1["quote"]}],
            "expected_total_cents": q1["total_cents"],
        },
    )
    p = await c["client"].post("/v1/plans/preview", headers=auth("emp"), json=onb_body)
    assert p.status_code == 200, p.text
    onb_row = await submit(
        c,
        {
            **onb_body,
            "auto_execute": True,
            "confirmed_plan_digest": p.json()["confirmation_digest"],
            "auto_confirmation": p.json()["auto_confirmation"],
        },
    )

    # 2. standalone procurement: stop at finance gate, then return-for-correction
    proc_body = dict(
        business_type="procurement",
        text="C6 采购续办",
        purpose="C6 采购续办",
        department_id="front",
        lines=[
            {
                "item_id": "ci-seat",
                "quantity": 1,
                "assignee_ids": ["emp"],
                "quote": q1["quote"],
            },
            {
                "item_id": "sandbox-seat",
                "quantity": 1,
                "assignee_ids": ["emp"],
                "quote": q2["quote"],
            },
        ],
        expected_total_cents=q1["total_cents"] + q2["total_cents"],
        auto_execute=True,
    )
    proc_created = await c["client"].post(
        "/v1/procurement/requests",
        headers={**auth("emp"), "Idempotency-Key": str(uuid4())},
        json=proc_body,
    )
    assert proc_created.status_code == 200, proc_created.text
    proc_row = proc_created.json()
    assert (await decide(c, proc_row, "lead", "procurement")).status_code == 200
    assert (
        await c["client"].post(
            f"/v1/approval-requests/{proc_row['id']}/cancel", headers=auth("emp")
        )
    ).status_code == 200

    proc_sid = await new(c, "procurement")
    onb_sid = await new(c, "onboarding")

    proc_before_return = ok(
        await c["client"].get(BASE + f"/{proc_sid}/unfinished", headers=auth("emp"))
    )["items"]
    assert [i["request_ref"]["id"] for i in proc_before_return] == [proc_row["id"]]
    assert proc_before_return[0]["case"] == "needs_return"
    assert "correction_id" not in proc_before_return[0]
    assert set(proc_before_return[0]["remaining"]) <= {"订单", "席位"}
    _assert_no_internal_ids(proc_before_return[0])

    proc_detail = ok(
        await c["client"].get(f"/v1/approval-requests/{proc_row['id']}", headers=auth("lead"))
    )
    gate_id = proc_detail["current_gate"]
    ret_actor = "lead" if gate_id == "procurement" else "finance"
    ret = await c["client"].post(
        f"/v1/approval-requests/{proc_row['id']}/return-for-correction",
        headers=auth(ret_actor),
        json=dict(
            operation_key=str(uuid4()),
            source_version=proc_detail["plan_hash"],
            gate_id=gate_id,
            reason="补齐说明后重办",
            fields=["purpose"],
        ),
    )
    assert ret.status_code == 200, ret.text
    proc_cid = ret.json()["correction"]["id"]

    proc_after_return = ok(
        await c["client"].get(BASE + f"/{proc_sid}/unfinished", headers=auth("emp"))
    )["items"]
    assert proc_after_return[0]["case"] == "resumable"
    assert proc_after_return[0]["correction_id"] == proc_cid
    _assert_no_internal_ids(proc_after_return[0])

    onb_items = ok(await c["client"].get(BASE + f"/{onb_sid}/unfinished", headers=auth("emp")))[
        "items"
    ]
    assert [i["request_ref"]["id"] for i in onb_items] == [onb_row["id"]]
    assert onb_items[0]["case"] == "running"

    # Change only the stored source digest in this isolated test tenant.
    async with c["service"].connection() as conn, conn.transaction():
        changed = await conn.execute(
            "UPDATE approval_requests SET plan_hash=%s WHERE tenant=%s AND id=%s",
            ("0" * 64, c["tenant"], proc_row["id"]),
        )
        assert changed.rowcount == 1
    invalid = ok(
        await c["client"].get(f"/v1/approval-requests/{proc_row['id']}", headers=auth("emp"))
    )
    assert invalid["revision_scope"] == {
        "available": False,
        "reason": "procurement_revision_source_invalid",
    }
    await _assert_returned_unverified(c, proc_sid, proc_row["id"], proc_cid)


async def test_unfinished_returned_personnel_with_stale_approval_source(assets):
    from tests.test_access_lifecycle_integration import advance, fixture
    from tests.test_p6_personnel_integration import confirm as p6_confirm
    from tests.test_p6_personnel_integration import detail, handover, intake

    c = assets
    await fixture(c)
    parent = await handover(c, await p6_confirm(c, await intake(c)))
    execution_path = f"/v1/approval-requests/{parent['execution']['id']}"
    original = ok(await c["client"].get(execution_path, headers=auth("finance")))
    await advance(c, original, "foundation")
    returned = ok(
        await c["client"].post(
            execution_path + "/return-for-correction",
            headers=auth("security"),
            json=dict(
                operation_key=str(uuid4()),
                source_version=original["plan_hash"],
                gate_id="access",
                reason="补充剩余回收的说明",
                fields=["text"],
            ),
        )
    )["correction"]
    assert returned["source_kind"] == "approval"
    await c["jobs"].run(original["id"])
    sid = await new(c, "offboarding")
    (item,) = ok(await c["client"].get(BASE + f"/{sid}/unfinished", headers=auth("emp")))["items"]
    assert item["case"] == "resumable" and item["correction_id"] == returned["id"]

    await _stale_correction(c, returned["id"])
    projected = await detail(c, parent)
    (pending,) = projected["corrections"]
    assert projected["status"] == "superseded"
    assert pending["id"] == returned["id"] and pending["result_id"] is None
    assert pending["source_version"] != original["plan_hash"]
    await _assert_returned_unverified(c, sid, parent["id"], returned["id"], kind="personnel")


async def test_unfinished_personnel_superseded_and_403_skip(assets, monkeypatch):
    c = assets
    from tests.test_access_lifecycle_integration import advance, fixture
    from tests.test_p6_personnel_integration import confirm as p6_confirm
    from tests.test_p6_personnel_integration import detail, handover, intake
    from tests.test_stage_workflow_integration import choose

    await fixture(c)
    parent = await handover(c, await p6_confirm(c, await intake(c)))
    original = (
        await c["client"].get(
            "/v1/approval-requests/" + parent["execution"]["id"], headers=auth("finance")
        )
    ).json()
    await advance(c, original, "foundation")
    rejected = await choose(c, original, "security", "access", decision="reject")
    assert rejected.status_code == 200, rejected.text
    await c["jobs"].run(original["id"])
    returned = await c["client"].post(
        f"/v1/personnel/requests/{parent['id']}/return-for-correction",
        headers=auth("hr"),
        json=dict(
            operation_key=str(uuid4()),
            source_version=str(parent["version"]),
            reason="补充剩余回收的说明",
            fields=["text"],
        ),
    )
    assert returned.status_code == 200, returned.text
    cid = returned.json()["correction"]["id"]
    projected = await detail(c, parent)
    assert projected["status"] == "superseded"

    sid = await new(c, "offboarding")
    before = await _db_snapshot(c)
    resp = await c["client"].get(BASE + f"/{sid}/unfinished", headers=auth("emp"))
    assert resp.status_code == 200, resp.text
    assert await _db_snapshot(c) == before
    items = resp.json()["items"]
    assert len(items) == 1
    assert items[0]["request_ref"] == {"kind": "personnel", "id": parent["id"]}
    assert items[0]["case"] == "resumable"
    assert items[0]["correction_id"] == cid
    assert items[0]["href"] == f"#/workspace/personnel/{parent['id']}"
    _assert_no_internal_ids(items[0])

    # Submit personnel continuation via assistant proposal with correction_id
    p = ok(
        await post(
            c,
            f"/{sid}/proposals",
            {
                "proposal_key": str(uuid4()),
                "expected_version": 0,
                "correction_id": cid,
                "request": {
                    "business_type": "offboarding",
                    "target_person_id": "emp",
                    "proposed_effective_at": datetime.now(UTC).isoformat(),
                    "text": "续办剩余回收",
                    "auto_execute": True,
                },
            },
        )
    )
    conf = await confirm(c, sid, p)
    sub = ok(
        await post(
            c,
            f"/{sid}/submissions",
            {"confirmation_id": conf["confirmation_id"]},
            key=str(uuid4()),
        )
    )
    child_id = sub["request_ref"]["id"]
    assert child_id != parent["id"]

    # Now old superseded parent must NOT show up; only child shows as running!
    after_items = ok(await c["client"].get(BASE + f"/{sid}/unfinished", headers=auth("emp")))[
        "items"
    ]
    assert [i["request_ref"]["id"] for i in after_items] == [child_id]
    assert after_items[0]["case"] == "running"

    # Test 403/404 skip on unreadable records
    from core.access_lifecycle import personnel

    orig_get = personnel.get

    async def deny_get(service, subject, request_id, **kwargs):
        if request_id == child_id:
            raise ApprovalError(403, "personnel_target_outside_scope")
        return await orig_get(service, subject, request_id, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(personnel, "get", deny_get)
        skipped = ok(await c["client"].get(BASE + f"/{sid}/unfinished", headers=auth("emp")))[
            "items"
        ]
        assert skipped == []


async def test_unfinished_second_generation_personnel_continuation(assets):
    c = assets
    from tests.test_access_lifecycle_integration import advance, fixture
    from tests.test_p6_personnel_integration import confirm as p6_confirm
    from tests.test_p6_personnel_integration import detail, handover, intake
    from tests.test_stage_workflow_integration import choose

    await fixture(c)
    p1 = await handover(c, await p6_confirm(c, await intake(c)))
    original = (
        await c["client"].get(
            "/v1/approval-requests/" + p1["execution"]["id"], headers=auth("finance")
        )
    ).json()
    await advance(c, original, "foundation")
    rejected = await choose(c, original, "security", "access", decision="reject")
    assert rejected.status_code == 200, rejected.text
    await c["jobs"].run(original["id"])
    ret1 = await c["client"].post(
        f"/v1/personnel/requests/{p1['id']}/return-for-correction",
        headers=auth("hr"),
        json=dict(
            operation_key=str(uuid4()),
            source_version=str(p1["version"]),
            reason="第一轮退回补正",
            fields=["text"],
        ),
    )
    assert ret1.status_code == 200, ret1.text
    c1 = ret1.json()["correction"]["id"]

    sid = await new(c, "offboarding")
    prop2 = ok(
        await post(
            c,
            f"/{sid}/proposals",
            {
                "proposal_key": str(uuid4()),
                "expected_version": 0,
                "correction_id": c1,
                "request": {
                    "business_type": "offboarding",
                    "target_person_id": "emp",
                    "proposed_effective_at": datetime.now(UTC).isoformat(),
                    "text": "二代续办",
                    "auto_execute": True,
                },
            },
        )
    )
    conf2 = await confirm(c, sid, prop2)
    sub2 = ok(
        await post(
            c,
            f"/{sid}/submissions",
            {"confirmation_id": conf2["confirmation_id"]},
            key=str(uuid4()),
        )
    )
    p2_id = sub2["request_ref"]["id"]
    p2 = await detail(c, {"id": p2_id})

    ret2 = await c["client"].post(
        f"/v1/personnel/requests/{p2_id}/return-for-correction",
        headers=auth("hr"),
        json=dict(
            operation_key=str(uuid4()),
            source_version=str(p2["version"]),
            reason="第二轮退回补正",
            fields=["text"],
        ),
    )
    assert ret2.status_code == 200, ret2.text
    c2 = ret2.json()["correction"]["id"]

    items_2nd = ok(await c["client"].get(BASE + f"/{sid}/unfinished", headers=auth("emp")))["items"]
    assert [i["request_ref"]["id"] for i in items_2nd] == [p2_id]
    assert items_2nd[0]["case"] == "resumable"
    assert items_2nd[0]["correction_id"] == c2
    _assert_no_internal_ids(items_2nd[0])

    cur = ok(await c["client"].get(BASE + f"/{sid}", headers=auth("emp")))
    prop3 = ok(
        await post(
            c,
            f"/{sid}/proposals",
            {
                "proposal_key": str(uuid4()),
                "expected_version": cur["version"],
                "correction_id": c2,
                "request": {
                    "business_type": "offboarding",
                    "target_person_id": "emp",
                    "proposed_effective_at": datetime.now(UTC).isoformat(),
                    "text": "三代续办",
                    "auto_execute": True,
                },
            },
        )
    )
    conf3 = await confirm(c, sid, prop3)
    sub3 = ok(
        await post(
            c,
            f"/{sid}/submissions",
            {"confirmation_id": conf3["confirmation_id"]},
            key=str(uuid4()),
        )
    )
    p3_id = sub3["request_ref"]["id"]

    items_3rd = ok(await c["client"].get(BASE + f"/{sid}/unfinished", headers=auth("emp")))["items"]
    assert [i["request_ref"]["id"] for i in items_3rd] == [p3_id]
    assert items_3rd[0]["case"] == "running"
    assert "correction_id" not in items_3rd[0]
