"""Submitted chat reads the original authorized request, without applying new facts."""

import pytest
from core.assistant.submitted_procurement import followup

from tests.test_d2_assistant_integration import ok
from tests.test_d4_procurement_integration import commit, proposal
from tests.test_d8_followup_integration import closed, opa_server, procurement, read, submitted
from tests.test_p7_procurement_integration import decide, detail, drive, quote

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration


def ref(row):
    return {"request_ref": {"kind": "approval", "id": row["id"]}}


async def ask(c, who, submissions, text):
    service = c["service"]
    subject = service.current_subject(who, c["tenant"])
    async with service.session() as (conn, _), conn.transaction():
        answer = await followup(conn, service.on_connection(conn), subject, submissions, text)
    assert list(answer) == ["procurement_reply"]
    return answer["procurement_reply"]


async def test_reply_reads_the_same_live_progress_as_d8_without_changing_original(procurement):
    c = procurement
    sid, original = await submitted(c)
    rid = original["id"]
    before = await detail(c, rid)
    stock_before = c["store"].snapshot(c["tenant"])
    label = ok(await read(c, sid, rid))["facts"]["progress"]["label"]
    reply = await ask(c, "emp", [ref(original)], "我的采购为什么还没完成？两席怎么办？")
    assert rid in reply and label in reply and "等待" in reply
    quantity = await ask(c, "emp", [ref(original)], "两席呢？")
    assert "原申请未变更" in quantity
    fallback = await ask(c, "emp", [ref(original)], "能减一席吗？")
    assert "原申请未变更" in fallback
    assert (await detail(c, rid))["business"] == before["business"]
    assert c["store"].snapshot(c["tenant"]) == stock_before

    ok(await decide(c, rid, original["plan_hash"], "procurement", "lead"))
    assert await drive(c, rid) == "succeeded"
    live = ok(await read(c, sid, rid))["facts"]["progress"]["label"]
    delivered = await ask(c, "emp", [ref(original)], "现在状态如何？")
    assert live != label and live in delivered and "逐项回执已核实 1/1 席" in delivered
    [delivery] = (await detail(c, rid))["procurement_result"]["deliveries"]
    async with c["service"].connection() as conn:
        await conn.execute(
            "DELETE FROM mockcorp_receipts WHERE tenant=%s AND key=%s",
            (c["tenant"], delivery["receipt_key"]),
        )
    unproven = await ask(c, "emp", [ref(original)], "现在交付进度如何？")
    assert "没有核实到逐项交付回执" in unproven and "实际回执已核验" not in unproven


async def test_disambiguates_own_submissions_and_does_not_read_unlinked_or_other_owner(procurement):
    c = procurement
    _, first = await submitted(c)
    _, second = await submitted(c)
    _, unlinked = await submitted(c)
    refs = [ref(first), ref(second)]
    first_id, second_id, unlinked_id = first["id"], second["id"], unlinked["id"]

    ambiguous = await ask(c, "emp", refs, "原单的进度呢？")
    assert "请选择" in ambiguous and first_id in ambiguous and second_id in ambiguous
    chosen = await ask(c, "emp", refs, f"申请 {second_id} 的进度如何？")
    assert second_id in chosen and first_id not in chosen and "等待" in chosen
    refused = await ask(c, "emp", refs, f"申请 {unlinked_id} 的状态是什么？")
    assert "无法核实" in refused and unlinked_id not in refused
    denied = await ask(c, "lead", refs, f"申请 {second_id} 的状态是什么？")
    assert "无法核实" in denied and second_id not in denied


async def test_partial_delivery_only_counts_seats_with_individual_receipts(procurement):
    c = procurement
    q = ok(await quote(c, "ci-seat", 2, "hr"))
    sid, plan = await proposal(
        c,
        [dict(item_id="ci-seat", quantity=2, assignee_ids=["emp", "peer"], quote=q["quote"])],
        11000,
        "hr",
    )
    original = await commit(c, sid, plan, "hr")
    rid = original["id"]
    ok(await decide(c, rid, original["plan_hash"], "procurement", "lead"))
    assert await drive(c, rid) == "succeeded"
    deliveries = (await detail(c, rid, "hr"))["procurement_result"]["deliveries"]
    assert len(deliveries) == 2
    async with c["service"].connection() as conn:
        await conn.execute(
            "DELETE FROM mockcorp_receipts WHERE tenant=%s AND key=%s",
            (c["tenant"], deliveries[1]["receipt_key"]),
        )
    reply = await ask(c, "hr", [ref(original)], "交付进度怎么样？")
    assert "逐项回执已核实 1/2 席" in reply and "另有 1 席未核实交付" in reply
    assert "实际回执已核验" not in reply
