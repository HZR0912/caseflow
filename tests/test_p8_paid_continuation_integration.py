"""Combined onboarding correction through real PG/OPA and MockCorp receipts."""

import asyncio
import json
from uuid import uuid4

import pytest

from tests.test_p0_p1_http_closure import auth, closed, opa_server  # noqa: F401
from tests.test_p5_onboarding_integration import business_today, prepare_person, prepare_template
from tests.test_p7_procurement_integration import decide, detail, drive, ledger, quote
from tests.test_p7_procurement_integration import procurement as procurement

pytestmark = pytest.mark.integration


async def create(c, body, correction=None, key=None, actor="emp"):
    headers = {**auth(actor), **({"Correction-Id": correction} if correction else {})}
    preview = await c["client"].post("/v1/plans/preview", headers=headers, json=body)
    assert preview.status_code == 200, preview.text
    assert preview.json()["status"] == "awaiting_approval", preview.text
    confirmed = {
        **body,
        "auto_execute": True,
        "confirmed_plan_digest": preview.json()["confirmation_digest"],
        "auto_confirmation": preview.json()["auto_confirmation"],
    }
    headers["Idempotency-Key"] = key or str(uuid4())
    result = await c["client"].post("/v1/approval-requests", headers=headers, json=confirmed)
    assert result.status_code == 200, result.text
    return result.json(), headers, confirmed


async def initial(c, items=("sandbox-seat", "ci-seat")):
    await prepare_template(c)
    await prepare_person(c, "emp", username="paid_continuation")
    qs = [(await quote(c, item, 1)).json() for item in items]
    body = dict(
        text="入职并采购开发工具",
        today=business_today().isoformat(),
        target_person_ids=["emp"],
        facts={},
        procurement=dict(
            purpose="入职完整工具需求",
            expected_total_cents=sum(q["total_cents"] for q in qs),
            lines=[dict(item_id=q["item_id"], quantity=1, quote=q["quote"]) for q in qs],
        ),
    )
    row, _, _ = await create(c, body)
    return row, body


async def approve(c, row, gate, actor):
    result = await decide(c, row["id"], row["plan_hash"], gate, actor)
    assert result.status_code == 200, result.text
    return await drive(c, row["id"])


async def return_request(c, row, gate):
    actor = "finance" if gate == "finance" else "lead"
    current = await detail(c, row["id"], actor)
    assert current["can_return_correction"], current["status"]
    result = await c["client"].post(
        f"/v1/approval-requests/{row['id']}/return-for-correction",
        headers=auth(actor),
        json=dict(
            operation_key=str(uuid4()),
            source_version=row["plan_hash"],
            gate_id=gate,
            reason="补充原入职工具用途并保留所有原效果",
            fields=["purpose"],
        ),
    )
    assert result.status_code == 200, result.text
    await drive(c, row["id"])
    return result.json()["correction"]["id"]


@pytest.mark.parametrize("boundary", ["foundation", "finance"])
async def test_paid_correction_completes_with_new_independent_approvals(procurement, boundary):
    c = procurement
    parent, body = await initial(c)
    baseline = c["store"].snapshot(c["tenant"])
    if boundary == "finance":
        for gate in ("foundation", "procurement"):
            assert await approve(c, parent, gate, "lead") == "awaiting_approval"
    cid = await return_request(c, parent, boundary)
    before = c["store"].snapshot(c["tenant"])
    body["procurement"]["purpose"] = "补充研发构建与自动化测试职责"
    child, headers, confirmed = await create(c, body, cid)
    assert all(not g["decision"] for g in child["gates"])
    assert child["snapshot"]["onboarding_p5"]["continuation"]["source_id"] == parent["id"]
    assert c["store"].snapshot(c["tenant"]) == before
    assert (
        await decide(c, child["id"], child["plan_hash"], "foundation", "emp")
    ).status_code == 403
    for gate in ("foundation", "procurement"):
        assert await approve(c, child, gate, "lead") == "awaiting_approval"
        now = c["store"].snapshot(c["tenant"])
        for name in ("orders", "seats", "balance_cents", "refunds"):
            assert now[name] == before[name]
    assert await approve(c, child, "finance", "finance") == "succeeded"
    after = c["store"].snapshot(c["tenant"])
    assert len(after["users"]) == len(baseline["users"]) + 1
    assert len(after["orders"]) == len(after["seats"]) == 2
    assert after["balance_cents"] == baseline["balance_cents"] - 505400
    if boundary == "finance":
        for name in ("users", "mailboxes", "members", "tickets"):
            assert after[name] == before[name]
    assert not after["refunds"]
    page = await ledger(c)
    assert page["journal_total_cents"] == page["state_balance_cents"] == after["balance_cents"]
    assert len([e for e in page["items"] if e["entry_type"] == "purchase"]) == 2
    replays = await asyncio.gather(
        *[
            c["client"].post("/v1/approval-requests", headers=headers, json=confirmed)
            for _ in range(2)
        ]
    )
    assert all(r.status_code == 200 and r.json()["id"] == child["id"] for r in replays)
    conflict = await c["client"].post(
        "/v1/approval-requests",
        json=confirmed,
        headers={**headers, "Idempotency-Key": str(uuid4())},
    )
    assert conflict.status_code == 409
    assert c["store"].snapshot(c["tenant"]) == after
    assert (await detail(c, parent["id"]))["plan_hash"] == parent["plan_hash"]
    async with c["service"].connection() as conn:
        grants = await (
            await conn.execute(
                "SELECT * FROM onboarding_temporary_grants WHERE request_id=%s AND system='money'",
                (child["id"],),
            )
        ).fetchall()
    assert len(grants) == 2


@pytest.mark.parametrize(
    "boundary",
    [
        "order_1",
        "bind_1_1",
        "reprice",
        "balance",
        "multigeneration",
        "binding_refused",
        "expired_quote",
    ],
)
async def test_paid_and_delivered_receipts_survive_correction(procurement, monkeypatch, boundary):
    from core.tools.execution import ExecutionService

    c = procurement
    if boundary in {"reprice", "balance", "binding_refused", "expired_quote"}:
        # Supplier catalog mutations must reach the same actual supplier instance.
        # These cases use signed HTTP/ASGI calls and real PG/OPA, not MCP.
        from core.tools.gateway import HttpToolGateway
        from core.tools.grant import CallAuthorizer

        c["jobs"].gateway_factory = lambda settings, _: HttpToolGateway(
            settings.mockcorp_url,
            "Bearer service",
            c["provider"],
            authorizer=CallAuthorizer(settings.provider_grant_secret.get_secret_value()),
        )
    if boundary == "balance":
        from apps.mockcorp.procurement import CATALOG

        monkeypatch.setitem(CATALOG["sandbox-seat"], "unit_price_cents", 6000000)
        c["holder"][0] = c["holder"][0].model_copy(
            update={
                "auth_credentials": [
                    i.model_copy(update={"approval_limit_cents": 10000000})
                    if i.user_id == "finance"
                    else i
                    for i in c["holder"][0].auth_credentials
                ]
            }
        )
    parent, body = await initial(c)
    original_amount = body["procurement"]["expected_total_cents"]
    stop_step = "bind_1_1" if boundary == "bind_1_1" else "order_1"
    for gate in ("foundation", "procurement"):
        assert await approve(c, parent, gate, "lead") == "awaiting_approval"
    approved = await decide(c, parent["id"], parent["plan_hash"], "finance", "finance")
    assert approved.status_code == 200, approved.text

    class WorkerExit(BaseException):
        pass

    save = ExecutionService.save

    async def stop_after_receipt(self, conn, journal):
        await save(self, conn, journal)
        if any(e["step_id"] == stop_step and e["status"] == "succeeded" for e in journal["steps"]):
            raise WorkerExit()

    with monkeypatch.context() as patch:
        if boundary == "binding_refused":
            from apps.mockcorp import service as provider
            from apps.mockcorp.domain import BusinessError

            apply = provider.apply

            def refused(state, operation, payload, **kwargs):
                if operation == "money.bind_seat":
                    raise BusinessError(409, "purchased_seat_limit")
                return apply(state, operation, payload, **kwargs)

            patch.setattr(provider, "apply", refused)
            assert await drive(c, parent["id"]) == "blocked"
        else:
            patch.setattr(ExecutionService, "save", stop_after_receipt)
            with pytest.raises(WorkerExit):
                await drive(c, parent["id"])
    if boundary != "binding_refused":
        cancelled = await c["client"].post(
            f"/v1/approval-requests/{parent['id']}/cancellation",
            headers=auth("emp"),
            json=dict(
                operation_id=str(uuid4()),
                plan_hash=parent["plan_hash"],
                reason="补充剩余入职工具用途",
            ),
        )
        assert cancelled.status_code == 200, cancelled.text
        await drive(c, parent["id"])
    cid = await return_request(c, parent, "finance")
    before = c["store"].snapshot(c["tenant"])
    assert len(before["orders"]) == (2 if boundary in {"bind_1_1", "binding_refused"} else 1)
    assert len(before["seats"]) == (1 if boundary == "bind_1_1" else 0)
    if boundary in {"reprice", "expired_quote"}:
        from apps.mockcorp.procurement import CATALOG

        if boundary == "reprice":
            monkeypatch.setitem(CATALOG["ci-seat"], "unit_price_cents", 6500)
        else:
            from types import SimpleNamespace

            from apps.mockcorp import procurement as supplier

            clock = supplier.time.time
            monkeypatch.setattr(supplier, "time", SimpleNamespace(time=lambda: clock() + 1000))
        stale = await c["client"].post(
            "/v1/plans/preview", headers={**auth("emp"), "Correction-Id": cid}, json=body
        )
        assert stale.status_code == 409, stale.text
        assert c["store"].snapshot(c["tenant"]) == before
    paid_items = {o["item"] for o in before["orders"].values()}
    total = 0
    for line in body["procurement"]["lines"]:
        if line["item_id"] in paid_items:
            # A paid historical quote is not re-confirmed for a second charge.
            line["quote"] = "historical-quote-no-longer-valid"
        else:
            q = (await quote(c, line["item_id"], 1)).json()
            line["quote"] = q["quote"]
            total += q["total_cents"]
    body["procurement"]["expected_total_cents"] = total
    child, _, _ = await create(c, body, cid)
    assert child["snapshot"]["procurement"]["total_cents"] == total
    amount = max(original_amount, total + sum(o["total_cents"] for o in before["orders"].values()))
    assert child["snapshot"]["procurement"]["approval_total_cents"] == amount
    assert child["gates"][-1]["contract"]["candidate_scope"]["amount_cents"] == amount
    if boundary == "balance":
        assert total < before["balance_cents"] < amount
    if boundary == "multigeneration":
        for _ in range(2):
            previous = child
            cid = await return_request(c, child, "foundation")
            child, _, _ = await create(c, body, cid)
            proof = child["snapshot"]["onboarding_p5"]["continuation"]
            assert proof["source_id"] == previous["id"]
            assert proof["procurement"]["paid_cents"] == amount - total
            assert all(g["decision"] is None for g in child["gates"])
    for gate in ("foundation", "procurement"):
        assert await approve(c, child, gate, "lead") == "awaiting_approval"
        assert c["store"].snapshot(c["tenant"]) == before
    assert await approve(c, child, "finance", "finance") == "succeeded", json.dumps(
        await detail(c, child["id"]), ensure_ascii=False
    )
    after = c["store"].snapshot(c["tenant"])
    assert len(after["orders"]) == len(after["seats"]) == 2
    assert after["balance_cents"] == before["balance_cents"] - total
    for collection in ("users", "mailboxes", "members", "tickets"):
        assert after[collection] == before[collection]
    for collection in ("orders", "seats"):
        assert all(after[collection][key] == value for key, value in before[collection].items())
    page = await ledger(c)
    assert len([e for e in page["items"] if e["entry_type"] == "purchase"]) == 2
    assert page["journal_total_cents"] == after["balance_cents"]
    assert not after["refunds"]


async def test_external_aggregate_demand_correction_keeps_person_allocation(procurement):
    c = procurement
    await prepare_template(c)
    for person in ("emp", "peer"):
        await prepare_person(c, person, username="group_" + person)
    q = (await quote(c, "sandbox-seat", 2, "hr")).json()
    result = await c["client"].post(
        "/v1/procurement/requests",
        headers={**auth("hr"), "Idempotency-Key": str(uuid4())},
        json=dict(
            text="多人入职整单",
            purpose="两人原聚合需求",
            expected_total_cents=999800,
            onboarding_person_ids=["emp", "peer"],
            lines=[dict(item_id="sandbox-seat", quantity=2, quote=q["quote"])],
        ),
    )
    assert result.status_code == 200, result.text
    demand = result.json()
    for gate, actor in (("procurement", "lead"), ("finance", "finance")):
        await approve(c, demand, gate, actor)
    paid = c["store"].snapshot(c["tenant"])
    assert len(paid["orders"]) == 1 and not paid["seats"]
    body = dict(
        text="按原需求办理入职",
        today=business_today().isoformat(),
        facts={},
        target_person_ids=["emp"],
        procurement={"demand_request_id": demand["id"]},
    )
    parent, _, _ = await create(c, body)
    for gate in ("foundation", "procurement"):
        await approve(c, parent, gate, "lead")
    cid = await return_request(c, parent, "finance")
    child, _, _ = await create(c, body, cid)
    assert child["snapshot"]["procurement"]["total_cents"] == 0
    assert child["snapshot"]["procurement"]["approval_total_cents"] == 999800
    for gate, actor in (("foundation", "lead"), ("procurement", "lead"), ("finance", "finance")):
        await approve(c, child, gate, actor)
    assert (await detail(c, child["id"]))["status"] == "succeeded"
    after = c["store"].snapshot(c["tenant"])
    assert after["orders"] == paid["orders"] and after["balance_cents"] == paid["balance_cents"]
    assert len(after["seats"]) == 1
    assert next(iter(after["seats"].values()))["user_id"] == next(
        u["id"] for u in after["users"].values() if u["username"] == "group_emp"
    )
    # The other original assignee still owns their separate allocation and can finish.
    body["target_person_ids"] = ["peer"]
    peer, _, _ = await create(c, body, actor="peer")
    for gate, actor in (("foundation", "lead"), ("procurement", "lead"), ("finance", "finance")):
        await approve(c, peer, gate, actor)
    assert (await detail(c, peer["id"], "peer"))["status"] == "succeeded"
    final = c["store"].snapshot(c["tenant"])
    assert final["orders"] == paid["orders"] and final["balance_cents"] == paid["balance_cents"]
    assert len(final["seats"]) == 2
    assert all(final["seats"][key] == value for key, value in after["seats"].items())
    assert len([i for i in (await ledger(c))["items"] if i["entry_type"] == "purchase"]) == 1
