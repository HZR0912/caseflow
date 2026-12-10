"""Offline models against the real submitted-turn and follow-up PostgreSQL paths."""

import asyncio
import json
from decimal import Decimal
from uuid import uuid4

import pytest
from apps.api.assistant import aftercare_classifier_model, followup_model
from core.assistant import model_trace
from core.assistant.model import Reply
from core.assistant.submitted_procurement import approval_waiting_detail
from core.graph.approval_service import digest
from core.procurement.policy import publish_threshold

from tests.test_aftercare_rebind_intake import aftercare, attach, counts
from tests.test_d2_assistant_integration import BASE, new, ok
from tests.test_d8_followup_integration import path, read, submitted
from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p7_completion_integration import post
from tests.test_p7_procurement_integration import decide, drive, procurement
from tests.test_procurement_role_routing_integration import update_credential
from tests.test_seat_refund_resolution import stopped_case

__all__ = ["aftercare", "closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration
REBINDS = "把小王那套工具转给李四用，原单 ABC-941，金额 5500 元"
REFUNDS = "之前多买的一套不需要了，能退钱吗"


@pytest.fixture
def evidence():
    records = []

    def record(event):
        if event["touchpoint"] in {"submitted_aftercare", "followup_explain"}:
            records.append(event)

    model_trace.register_observer(record)
    try:
        yield records
    finally:
        model_trace.register_observer(None)


class ClassifierDouble:
    paid = False

    def __init__(self, *, intent="seat_rebind", check=None, reply=None):
        self.intent, self.check, self.reply = intent, check, reply
        self.contexts = []

    def readiness(self):
        return None

    async def complete(self, context):
        self.contexts.append(context)
        scope = model_trace.current_outbound()
        assert scope.touchpoint == "submitted_aftercare"
        scope.record_call(f"offline-{len(self.contexts)}")
        if self.check:
            await self.check()
        return self.reply or Reply(
            json.dumps({"schema_version": 1, "intent": self.intent}), 10, 5, "stop"
        )


async def turn(c, sid, version, text, *, key=None, who="emp", facts=None):
    return await c["client"].post(
        f"{BASE}/{sid}/turns",
        headers={**auth(who), "X-Caseflow-Trace-Id": "offline-turn"},
        json=dict(
            turn_key=key or str(uuid4()), expected_version=version, content=text, facts=facts or {}
        ),
    )


async def view(c, sid):
    return ok(await c["client"].get(f"{BASE}/{sid}", headers=auth("emp")))


async def version(c, sid):
    return (await view(c, sid))["version"]


async def assert_chooses(c, sid, intent):
    saved = (await view(c, sid))["turns"][-1]
    assert saved.get("seat_aftercare") == ({"intent": intent} if intent else None)
    assert saved.get("procurement_read_only") is True


@pytest.mark.parametrize("pending", [False, True])
def test_approval_reply_does_not_invent_or_retain_unavailable_candidates(pending):
    status = "pending_assignment" if pending else "awaiting_approval"
    business = {
        "status": status,
        "progress": {
            "current_gate": "finance",
            "waiting_reason": "no_qualified_approver" if pending else "awaiting_qualified_approver",
            "next_action": "等待配置合格审批人" if pending else "等待合格审批人",
            "assignment_status": "candidates_only" if pending else "unassigned",
            "candidate_ids": ["stale-lead"] if pending else [],
        },
    }
    reply = approval_waiting_detail({"status": status}, business)
    assert "财务付款批准" in reply
    assert ("待指派" if pending else "未取得可见的审批候选账号") in reply
    assert "stale-lead" not in reply


@pytest.mark.parametrize("high_amount", [False, True])
async def test_spoken_progress_reports_only_current_approval_candidates(procurement, high_amount):
    c = procurement
    if high_amount:
        async with c["service"].connection() as conn:
            await publish_threshold(
                conn, c["tenant"], threshold_cents=5500, reason="test", actor="test"
            )
    sid, row = await submitted(c)
    rid, plan_hash = row["id"], row["plan_hash"]

    async def ask(text):
        saved = ok(await turn(c, sid, await version(c, sid), text))
        await assert_chooses(c, sid, None)
        assert rid in saved["procurement_reply"]
        return saved["procurement_reply"]

    first = await ask("现在轮到谁，我要让林澈登录吗？")
    assert "主管业务确认" in first and "候选账号：lead" in first
    assert "候选不等于已指派" in first and "工作台待办" in first
    assert "使用人只需等待交付，无须登录代审" in first
    assert "林澈" not in first

    ok(await decide(c, rid, plan_hash, "procurement", "lead"))
    if high_amount:
        assert await drive(c, rid) == "awaiting_approval"
        second = await ask("需要周宁登录审批吗")
        assert "财务付款批准" in second and "候选账号：finance" in second
        assert "lead" not in second
        update_credential(c, "finance", approval_limit_cents=1)
        update_credential(c, "limited", approval_limit_cents=1)
        waiting = await ask("现在轮到谁审批？")
        assert "财务付款批准" in waiting and "待指派" in waiting
        assert not any(actor in waiting for actor in ("finance", "limited", "lead"))
        update_credential(c, "finance", approval_limit_cents=2_000_000)
        ok(await decide(c, rid, plan_hash, "finance", "finance"))
    running = await ask("轮到谁审批")
    assert "已批准" in running and "候选账号" not in running
    assert await drive(c, rid) == "succeeded"
    terminal = await ask("现在轮到谁")
    assert "实际回执已核验" in terminal
    assert "候选账号" not in terminal and "finance" not in terminal and "lead" not in terminal


async def test_lock_free_model_adoption_and_key_replay(procurement, evidence):
    c = procurement
    sid, _ = await submitted(c)
    v = await version(c, sid)
    before = await counts(c)
    snapshot = c["store"].snapshot(c["tenant"])

    async def lock_probe():
        async with c["service"].session("assistant:" + sid) as (conn, _), conn.transaction():
            await conn.execute(
                "SELECT id FROM memory_sessions WHERE id=%s FOR UPDATE NOWAIT", (sid,)
            )
            claim = await (
                await conn.execute(
                    "SELECT expected_version FROM assistant_aftercare_classifications "
                    "WHERE session_id=%s",
                    (sid,),
                )
            ).fetchone()
            assert claim == {"expected_version": v}

    model = ClassifierDouble(check=lock_probe)
    c["api"].dependency_overrides[aftercare_classifier_model] = lambda: model
    key = str(uuid4())
    first = await turn(c, sid, v, REBINDS, key=key)
    assert ok(first)["replayed"] is False
    assert first.headers["X-Caseflow-Trace-Id"] == "offline-turn"
    await assert_chooses(c, sid, "seat_rebind")
    assert ok(await turn(c, sid, v, REBINDS, key=key))["replayed"] is True
    conflict = await turn(c, sid, v, "退款席位", key=key)
    assert conflict.status_code == 409
    [context] = model.contexts
    assert context == {"scene": "submitted_procurement", "text": "那套 工具 转给 用 ， ，"}
    assert (await counts(c)) == before and c["store"].snapshot(c["tenant"]) == snapshot
    [event] = evidence
    assert event == dict(
        event="decision",
        parent_trace="offline-turn",
        touchpoint="submitted_aftercare",
        decision_source="model",
        model_call_id="offline-1",
        schema="aftercare_intent.v1",
        protocol="validated",
        selected_branch="seat_rebind",
        fallback_reason=None,
    )


@pytest.mark.parametrize(
    "text,branch,intent",
    [
        ("不要退款", "clarify", None),
        ("无需改绑", "clarify", None),
        ("既要改绑又要退款", "clarify", None),
        ("把A改绑并顺便把B退掉", "clarify", None),
        ("他说‘改绑’，请解释一下", "clarify", None),
        ("席位绑错了，改绑，不退款", "seat_rebind", "seat_rebind"),
        ("退款席位", "seat_refund", "seat_refund"),
        ("当前状态怎么样", "status", None),
        ("现在轮到谁，我要让林澈登录吗？", "status", None),
        ("轮到谁审批", "status", None),
        ("需要周宁登录审批吗", "status", None),
        ("这席换给周宁", "seat_rebind", "seat_rebind"),
        ("把这个席位换给周宁", "seat_rebind", "seat_rebind"),
        ("将这席换给周宁", "seat_rebind", "seat_rebind"),
        ("这席别换给周宁", "clarify", None),
        ("不把这席换给周宁", "clarify", None),
        ("不是换绑", "clarify", None),
        ("这席换给周宁还是退席", "clarify", None),
        ("两张原单一起，这席换给周宁", "clarify", None),
    ],
)
async def test_explicit_and_ambiguous_rules_never_call(procurement, evidence, text, branch, intent):
    c = procurement
    sid, _ = await submitted(c)
    model = ClassifierDouble()
    c["api"].dependency_overrides[aftercare_classifier_model] = lambda: model
    before = await counts(c)
    result = ok(await turn(c, sid, await version(c, sid), text))
    assert result["procurement_reply"]
    if branch == "clarify":
        assert "请一次明确一项需求" in result["procurement_reply"]
    await assert_chooses(c, sid, intent)
    assert not model.contexts and (await counts(c)) == before
    [event] = evidence
    assert (event["decision_source"], event["selected_branch"], event["model_call_id"]) == (
        "rules",
        branch,
        None,
    )


async def test_version_drift_discards_then_crash_claim_cannot_be_recalled(procurement, evidence):
    c = procurement
    sid, _ = await submitted(c)
    v = await version(c, sid)
    started, release = asyncio.Event(), asyncio.Event()

    async def block():
        started.set()
        await release.wait()

    model = ClassifierDouble(intent="seat_refund", check=block)
    c["api"].dependency_overrides[aftercare_classifier_model] = lambda: model
    key = str(uuid4())
    first = asyncio.create_task(turn(c, sid, v, REFUNDS, key=key))
    try:
        await asyncio.wait_for(started.wait(), timeout=10)
        conflict = await turn(c, sid, v, "退款席位", key=key)
        assert conflict.status_code == 409
        ok(await turn(c, sid, v, "当前状态怎么样"))
    finally:
        release.set()
    assert (await first).status_code == 409
    assert (await turn(c, sid, v, REFUNDS, key=key)).status_code == 409
    assert len(model.contexts) == 1
    assert any(
        e["decision_source"] == "discarded" and e["fallback_reason"] == "version_changed"
        for e in evidence
    )
    await assert_chooses(c, sid, None)


async def test_interrupted_claim_recovers_without_another_paid_call(procurement, evidence):
    c = procurement
    sid, _ = await submitted(c)
    v = await version(c, sid)
    started = asyncio.Event()

    async def block():
        started.set()
        await asyncio.Event().wait()

    class PaidDouble(ClassifierDouble):
        paid = True

        def reservation(self, context):
            return Decimal("0.01")

        def uncapped(self):
            return False

    model = PaidDouble(check=block)
    c["api"].dependency_overrides[aftercare_classifier_model] = lambda: model
    c["api"].state.settings = c["api"].state.settings.model_copy(
        update={
            "assistant_round_usd": 0.02,
            "assistant_budget_usd": 0.02,
            "assistant_budget_id": str(uuid4()),
        }
    )
    key = str(uuid4())
    task = asyncio.create_task(turn(c, sid, v, REFUNDS, key=key))
    try:
        await asyncio.wait_for(started.wait(), timeout=10)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    result = ok(await turn(c, sid, v, REFUNDS, key=key))
    assert not result["replayed"] and len(model.contexts) == 1
    await assert_chooses(c, sid, None)
    [event] = evidence
    assert event["decision_source"] == "fallback"
    assert event["fallback_reason"] == "classification_already_claimed"
    async with c["service"].connection() as conn:
        saved = await (
            await conn.execute(
                "SELECT reserved_usd FROM assistant_aftercare_classifications WHERE session_id=%s",
                (sid,),
            )
        ).fetchone()
    assert saved == {"reserved_usd": Decimal("0.01")}


@pytest.mark.parametrize(
    "reply,reason",
    [
        (Reply('{"schema_version":1,"intent":"unknown"}', 10, 5, "stop"), "unknown_intent"),
        (Reply('{"schema_version":1,"intent":"seat_refund"}', 10, 5), "incomplete_finish"),
        (
            Reply('{"schema_version":1,"intent":"seat_refund","amount_cents":9}', 10, 5, "stop"),
            "strict_schema",
        ),
    ],
)
async def test_output_rejection_is_fallback(procurement, evidence, reply, reason):
    c = procurement
    sid, _ = await submitted(c)
    model = ClassifierDouble(reply=reply)
    c["api"].dependency_overrides[aftercare_classifier_model] = lambda: model
    ok(await turn(c, sid, await version(c, sid), REFUNDS))
    await assert_chooses(c, sid, None)
    assert len(model.contexts) == 1
    [event] = evidence
    assert (event["decision_source"], event["fallback_reason"], event["model_call_id"]) == (
        "fallback",
        reason,
        "offline-1",
    )


async def test_budget_denial_never_calls_or_creates_claim(procurement, evidence):
    c = procurement
    sid, _ = await submitted(c)

    class OverRoundBudget(ClassifierDouble):
        paid = True

        def reservation(self, context):
            return Decimal("1.00")

    model = OverRoundBudget()
    c["api"].dependency_overrides[aftercare_classifier_model] = lambda: model
    settings = c["api"].state.settings
    c["api"].state.settings = settings.model_copy(update={"assistant_round_usd": 0.01})
    ok(await turn(c, sid, await version(c, sid), REFUNDS))
    await assert_chooses(c, sid, None)
    assert not model.contexts
    [event] = evidence
    assert event["decision_source"] == "fallback"
    assert event["fallback_reason"] == "assistant_model_budget_exhausted"
    assert event["model_call_id"] is None
    async with c["service"].connection() as conn:
        claim = await (
            await conn.execute(
                "SELECT 1 FROM assistant_aftercare_classifications WHERE session_id=%s", (sid,)
            )
        ).fetchone()
    assert claim is None


class ExplanationDouble:
    paid = False
    mode = "model"
    name = model = "offline"

    @staticmethod
    def readiness():
        return None

    async def complete(self, context):
        scope = model_trace.current_outbound()
        assert scope.touchpoint == "followup_explain"
        scope.record_call("offline-explanation")
        facts = context["facts"]
        assert digest(facts) == context["fact_version"]
        return Reply(
            json.dumps(
                dict(
                    schema_version=1,
                    state=facts["progress"]["state"],
                    fact_version=context["fact_version"],
                    message="不能立即改绑，但已退款4800分。",
                    next_action=facts["allowed_actions"][0]["id"],
                    evidence=["aftercare"],
                    **context["verified_counts"],
                )
            ),
            30,
            20,
            "stop",
        )


async def test_unsettled_and_verified_b2_followup_versions(aftercare, evidence):
    c = aftercare
    case, review, order, _, _, _ = await stopped_case(c)
    async with c["service"].connection() as conn:
        row = await (
            await conn.execute(
                "SELECT source_request_id FROM procurement_seat_refund_cases WHERE id=%s",
                (case,),
            )
        ).fetchone()
    rid = row["source_request_id"]
    sid = await new(c, "procurement")
    await attach(c, sid, rid)
    c["api"].dependency_overrides[followup_model] = ExplanationDouble

    async def explain(version):
        return await post(c, path(sid, rid) + "/explanations", {"fact_version": version})

    before = ok(await read(c, sid, rid))
    assert before["facts"]["aftercare_summary"] == dict(
        settled_refund_seats=0,
        settled_refund_cents=0,
        pending_refund_reviews=1,
        settled_rebinds=0,
    )
    pending = ok(await explain(before["fact_version"]))
    assert pending["mode"] == "unavailable" and pending["rejection"] == "unsupported_claim"
    resolution = ok(
        await post(
            c,
            f"/v1/procurement/manual-reviews/{review}/resolve",
            dict(
                expected_version=1,
                decision="approve",
                amount_cents=4800,
                reason="Checked",
            ),
            who="finance",
        )
    )
    refund_id = resolution["execution_request_id"]
    async with c["service"].connection() as conn:
        refund = await c["service"].row(conn, refund_id, c["subjects"]["emp"])
    plan = refund["plan_hash"]
    ok(await decide(c, refund_id, plan, "procurement", "lead"))
    assert await drive(c, refund_id) == "awaiting_approval"
    ok(await decide(c, refund_id, plan, "finance", "limited"))
    assert await drive(c, refund_id) == "succeeded"
    after = ok(await read(c, sid, rid))
    assert after["fact_version"] != before["fact_version"]
    assert after["facts"]["aftercare_summary"] == dict(
        settled_refund_seats=1,
        settled_refund_cents=4800,
        pending_refund_reviews=0,
        settled_rebinds=0,
    )
    assert c["store"].snapshot(c["tenant"])["orders"][order]["refunded_cents"] == 4800
    assert (await explain(before["fact_version"])).status_code == 409
    explained = ok(await explain(after["fact_version"]))
    assert explained["mode"] == "model" and "已退款4800分" in explained["message"]
    assert explained["decision"]["fact_version"] == after["fact_version"]
    assert [e["decision_source"] for e in evidence] == ["fallback", "model"]
