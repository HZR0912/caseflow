"""Original-key paid continuation, batch rollback and observation-dependent clarification."""

import json
from uuid import uuid4

import pytest

from tests.test_d2_assistant_integration import BASE, confirm, new, ok, plan, post
from tests.test_d5_onboarding_integration import body, commit, setup
from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p7_procurement_integration import decide, detail, drive, procurement, quote
from tests.test_p8_paid_continuation_integration import approve, initial, return_request

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration


@pytest.mark.parametrize("boundary", ["finance", "paid_order"])
async def test_assistant_continues_only_original_remaining_scope(
    procurement, monkeypatch, boundary
):
    from core.tools.execution import ExecutionService

    c = procurement
    parent, _ = await initial(c)
    for gate in ["foundation", "procurement"]:
        assert await approve(c, parent, gate, "lead") == "awaiting_approval"
    if boundary == "paid_order":
        assert (
            await decide(c, parent["id"], parent["plan_hash"], "finance", "finance")
        ).status_code == 200

        class WorkerExit(BaseException):
            pass

        save = ExecutionService.save

        async def stop(self, conn, journal):
            await save(self, conn, journal)
            if any(
                e["step_id"] == "order_1" and e["status"] == "succeeded" for e in journal["steps"]
            ):
                raise WorkerExit()

        with monkeypatch.context() as patch:
            patch.setattr(ExecutionService, "save", stop)
            with pytest.raises(WorkerExit):
                await drive(c, parent["id"])
        cancelled = await c["client"].post(
            "/v1/approval-requests/" + parent["id"] + "/cancellation",
            headers=auth("emp"),
            json=dict(
                operation_id=str(uuid4()), plan_hash=parent["plan_hash"], reason="补充剩余入职范围"
            ),
        )
        assert cancelled.status_code == 200, cancelled.text
        await drive(c, parent["id"])
    cid = await return_request(c, parent, "finance")
    before = c["store"].snapshot(c["tenant"])
    sid = await new(c, "onboarding", "emp")
    options = ok(await c["client"].get(BASE + f"/{sid}/onboarding-options", headers=auth("emp")))
    correction = next(x for x in options["corrections"] if x["id"] == cid)
    assert correction["ready"] and correction["retained_count"] >= 4
    assert correction["paid_cents"] == sum(o["total_cents"] for o in before["orders"].values())
    lines = []
    total = 0
    for line in correction["lines"]:
        q = None if line["paid"] else ok(await quote(c, line["item_id"], 1))
        total += q["total_cents"] if q else 0
        lines.append(
            dict(item_id=line["item_id"], quantity=1, **({"quote": q["quote"]} if q else {}))
        )
    request = body(
        purchase=dict(purpose="补充职责后继续剩余工具", expected_total_cents=total, lines=lines)
    )
    p = ok(
        await post(
            c,
            f"/{sid}/proposals",
            dict(proposal_key=str(uuid4()), expected_version=0, request=request, correction_id=cid),
        )
    )
    assert p["preview"]["manifest"]["approval_total_cents"] == 505400
    child = await commit(c, sid, p, "emp")
    for gate in ["foundation", "procurement"]:
        assert await approve(c, child, gate, "lead") == "awaiting_approval"
        current = c["store"].snapshot(c["tenant"])
        for field in [
            "users",
            "mailboxes",
            "members",
            "tickets",
            "orders",
            "seats",
            "balance_cents",
        ]:
            assert current[field] == before[field]
    assert await approve(c, child, "finance", "finance") == "succeeded", await detail(
        c, child["id"], "finance"
    )
    final = c["store"].snapshot(c["tenant"])
    assert len(final["orders"]) == len(final["seats"]) == 2
    assert final["balance_cents"] == 10000000 - 505400
    assert final["users"] == before["users"]
    assert (await detail(c, parent["id"]))["plan_hash"] == parent["plan_hash"]


async def test_batch_audit_failure_rolls_back_children_and_original_key_can_retry(
    procurement, monkeypatch
):
    from core.audit.chain import AuditChain

    c = procurement
    await setup(c)
    sid = await new(c, "onboarding", "hr")
    key = str(uuid4())
    payload = dict(expected_version=0, person_ids=["emp", "peer"], item_ids=[])
    original = AuditChain.append

    async def fail(self, conn, tenant, actor, action, data, *args, **kwargs):
        if action == "assistant.onboarding.batch.create":
            raise RuntimeError("injected_d5_audit_failure")
        return await original(self, conn, tenant, actor, action, data, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(AuditChain, "append", fail)
        with pytest.raises(RuntimeError, match="injected_d5_audit_failure"):
            await post(c, f"/{sid}/onboarding-batch", payload, "hr", key)
    async with c["service"].connection() as conn:
        count = await (
            await conn.execute(
                "SELECT count(*) AS n FROM assistant_onboarding_batches WHERE tenant=%s",
                (c["tenant"],),
            )
        ).fetchone()
        assert count["n"] == 0
    current = ok(await c["client"].get(BASE + "/" + sid, headers=auth("hr")))
    assert current["version"] == 0
    created = ok(await post(c, f"/{sid}/onboarding-batch", payload, "hr", key))
    assert len(created["members"]) == 2
    for actor in ["peer", "lead", "other"]:
        assert (
            await c["client"].get(BASE + f"/{sid}/onboarding-batch", headers=auth(actor))
        ).status_code == 404


@pytest.mark.parametrize("has_hr", [False, True])
@pytest.mark.parametrize("purchase", [False, True])
async def test_model_double_uses_real_hr_observation_before_next_step(
    procurement, has_hr, purchase
):
    from tests.test_d3_assistant_integration import ScriptedModel, install

    c = procurement
    if has_hr:
        await setup(c)
    sid = await new(c, "onboarding", "emp")

    async def choose(ctx):
        from core.assistant.onboarding_options import MODEL_READ_GUIDE

        assert ctx["onboarding_read_guide"] == MODEL_READ_GUIDE
        assert ("onboarding_purchase_guide" in ctx) == purchase
        observed = ctx["observations"]
        if not observed:
            return {"intent": "onboarding", "queries": [{"tool": "people"}]}
        if not observed[0]["items"]:
            return {"intent": "onboarding", "questions": ["missing_evidence"]}
        if len(observed) == 1:
            return {
                "intent": "onboarding",
                "queries": [{"tool": "templates", "ref": observed[0]["items"][0]["ref"]}],
            }
        return {
            "intent": "onboarding",
            "candidate": {
                "action": "prepare_onboarding",
                "evidence": [observed[0]["items"][0]["ref"], observed[1]["items"][0]["ref"]],
            },
        }

    model = ScriptedModel(choose)
    install(c, model)
    turn = ok(
        await post(
            c,
            f"/{sid}/turns",
            dict(
                turn_key=str(uuid4()),
                expected_version=0,
                content="请查询我的 HR 事实与岗位依据后办理入职"
                + ("，附带采购" if purchase else ""),
            ),
        )
    )
    result = ok(
        await post(
            c, f"/{sid}/runs", dict(turn_key=turn["turn_key"], expected_version=turn["version"])
        )
    )
    assert result["mode"] == "test_model" and result["status"] == "completed", json.dumps(
        result, ensure_ascii=False
    )
    decision = result["result"]["decision"]
    assert bool(decision["candidate"]) == has_hr
    assert [o["tool"] for o in result["result"]["observations"]] == (
        ["people", "templates"] if has_hr else ["people"]
    )
    assert not c["store"].snapshot(c["tenant"])["orders"]


async def test_conversation_changes_require_hr_sources_and_invalidate_confirmation(procurement):
    c = procurement
    await setup(c)
    baseline = c["store"].snapshot(c["tenant"])
    sid = await new(c, "onboarding", "hr")
    original = await plan(c, sid, body(), who="hr")
    confirmation = await confirm(c, sid, original, "hr")
    turn = ok(
        await post(
            c,
            f"/{sid}/turns",
            dict(
                turn_key=str(uuid4()),
                expected_version=original["version"],
                content="明天到岗，权限改为读写",
            ),
            "hr",
        )
    )
    opts = ok(await c["client"].get(BASE + f"/{sid}/onboarding-options", headers=auth("hr")))
    person = next(p for p in opts["people"] if p["person_id"] == "emp")
    assert opts["can_confirm_hr"] and person["allowed_resources"]
    assert person["requested_changes"]["permission"] == "write"
    assert person["requested_changes"]["start_date"]
    denied = await post(
        c,
        f"/{sid}/proposals",
        dict(
            proposal_key=str(uuid4()),
            expected_version=turn["version"],
            request=body(),
        ),
        "hr",
    )
    assert denied.status_code == 409 and "requires_hr_confirmation" in denied.text
    personnel = dict(
        person_id="emp",
        username=person["username"],
        display_name=person["display_name"],
        job_role=person["job_role"],
        employment_start=person["requested_changes"]["start_date"],
        employment_end=person["employment_end"],
        expected_version=person["version"],
    )
    assert (
        await c["client"].put("/v1/onboarding/personnel", headers=auth("emp"), json=personnel)
    ).status_code == 403
    ok(await c["client"].put("/v1/onboarding/personnel", headers=auth("hr"), json=personnel))
    template = {
        k: person[k] for k in ["department_id", "job_role", "repo_id", "project_id", "email_domain"]
    }
    template.update(permission="write", expected_version=person["template_version"])
    ok(await c["client"].put("/v1/onboarding/templates", headers=auth("hr"), json=template))
    revised = await plan(c, sid, body(), version=turn["version"], who="hr")
    assert revised["revision"] == original["revision"] + 1
    assert revised["preview"]["onboarding"]["future_effective"]
    assert revised["proposal_digest"] != original["proposal_digest"]
    stale = await post(
        c,
        f"/{sid}/submissions",
        dict(
            confirmation_id=confirmation["confirmation_id"],
        ),
        "hr",
        confirmation["confirmation_id"],
    )
    assert stale.status_code == 409
    assert c["store"].snapshot(c["tenant"]) == baseline
