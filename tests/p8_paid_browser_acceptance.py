"""Real combined P8 pages with separate API, worker and MCP supplier processes."""

import asyncio

import pytest

from tests.p5_browser_acceptance import LiveApplication
from tests.p7_browser_acceptance import ProcurementApplication
from tests.test_p0_p1_http_closure import auth, closed, opa_server  # noqa: F401
from tests.test_p5_onboarding_integration import prepare_person, prepare_template
from tests.test_p7_procurement_integration import ledger
from tests.test_p7_procurement_integration import procurement as procurement

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("boundary", ["foundation", "finance"])
async def test_real_paid_onboarding_correction_pages(procurement, boundary):
    c = procurement
    await prepare_template(c)
    await prepare_person(c, "emp", username="paid_page")
    live = ProcurementApplication(c)

    async def page(action, actor="emp", request_id=None, **kwargs):
        return await LiveApplication.browser(live, action, actor, request_id, **kwargs)

    purchase = dict(purpose="入职开发与构建工具", items=["sandbox-seat", "ci-seat"], total=505400)
    try:
        await live.start()
        parent = (await page("submit", mode="form", purchase=purchase))["submission"]
        live.request_ids.append(parent["id"])
        if boundary == "finance":
            for next_gate in ("procurement", "finance"):
                await page("approve", "lead", parent["id"])
                await live.until(parent["id"], "awaiting_approval", next_gate)
        before = c["store"].snapshot(c["tenant"])
        returned = await page(
            "return_correction", "finance" if boundary == "finance" else "lead", parent["id"]
        )
        child = (
            await page(
                "correct", request_id=parent["id"], mode="form", purchase=purchase, mobile=True
            )
        )["submission"]
        live.request_ids.append(child["id"])
        for next_gate in ("procurement", "finance"):
            await page("approve", "lead", child["id"])
            await live.until(child["id"], "awaiting_approval", next_gate)
            current = c["store"].snapshot(c["tenant"])
            for field in ("orders", "seats", "balance_cents"):
                assert current[field] == before[field]
        live.stop(live.worker)
        live.stop(live.api)
        await live.start_api("api-restarted")
        live.start_worker("worker-restarted")
        await page("approve", "finance", child["id"])
        final = await live.until(child["id"], "succeeded")
        observed = await page("observe", request_id=child["id"], mobile=True, statusText="已完成")
        state = c["store"].snapshot(c["tenant"])
        assert len(state["orders"]) == len(state["seats"]) == 2
        assert state["balance_cents"] == before["balance_cents"] - 505400
        if boundary == "finance":
            for field in ("users", "mailboxes", "members", "tickets"):
                assert state[field] == before[field]
        account = await ledger(c)
        assert account["journal_total_cents"] == state["balance_cents"]
        assert len([i for i in account["items"] if i["entry_type"] == "purchase"]) == 2
        live.report(
            dict(
                result="passed",
                boundary=boundary,
                original=parent,
                correction=returned,
                final=final,
                ledger=account,
                observed=observed,
            )
        )
    finally:
        await live.close()


@pytest.mark.parametrize("boundary", ["order_1", "bind_1_1"])
async def test_real_remaining_paid_pages_after_supplier_loss_and_worker_restart(
    procurement, boundary
):
    c = procurement
    await prepare_template(c)
    await prepare_person(c, "emp", username="paid_restart_page")
    live = ProcurementApplication(c)

    async def page(action, actor="emp", request_id=None, **kwargs):
        return await LiveApplication.browser(live, action, actor, request_id, **kwargs)

    purchase = dict(purpose="分段付款交付后补正", items=["sandbox-seat", "ci-seat"], total=505400)
    try:
        await live.start()
        parent = (await page("submit", mode="form", purchase=purchase))["submission"]
        live.request_ids.append(parent["id"])
        for gate in ("procurement", "finance"):
            await page("approve", "lead", parent["id"])
            await live.until(parent["id"], "awaiting_approval", gate)
        live.stop(live.worker)
        marker = live.output / "actual-commit-boundary.txt"
        live.env.update(
            CASEFLOW_P8_MARKER=str(marker),
            CASEFLOW_P8_BOUNDARY=boundary,
            CASEFLOW_P8_QUEUE=live.queue,
        )
        live.worker = live.spawn(
            "worker-fault",
            "import runpy; runpy.run_module('tests.p8_paid_worker_barrier', run_name='__main__')",
        )
        await page("approve", "finance", parent["id"])
        for _ in range(1200):
            if marker.exists():
                break
            assert live.worker.poll() is None, live.output
            await asyncio.sleep(0.1)
        assert marker.exists(), live.output
        old_pid = live.worker.pid
        live.stop(live.worker)
        before = c["store"].snapshot(c["tenant"])
        assert len(before["orders"]) == (1 if boundary == "order_1" else 2)
        assert len(before["seats"]) == (0 if boundary == "order_1" else 1)
        await page("cancel", request_id=parent["id"])
        if boundary == "order_1":
            from tests.test_p5_onboarding_integration import business_today

            denied = await live.client.post(
                "/v1/plans/preview",
                headers=auth("emp"),
                json=dict(
                    text="未知原付款不得换键",
                    today=business_today().isoformat(),
                    facts={},
                    target_person_ids=["emp"],
                    procurement={
                        "purpose": purchase["purpose"],
                        "expected_total_cents": 0,
                        "lines": [],
                    },
                ),
            )
            assert denied.status_code == 409 and "reconciliation" in denied.text, denied.text
            assert c["store"].snapshot(c["tenant"]) == before
        live.stop(live.api)
        await live.start_api("api-restarted")
        live.start_worker("worker-restarted")
        assert live.worker.pid != old_pid
        for _ in range(600):
            current = (
                await live.client.get(
                    "/v1/approval-requests/" + parent["id"], headers=auth("finance")
                )
            ).json()
            if current.get("revision_scope", {}).get("available") and current.get(
                "can_return_correction"
            ):
                break
            await asyncio.sleep(0.2)
        assert current["revision_scope"]["available"], current
        await page("return_correction", "finance", parent["id"])
        # Native multi-select follows catalog order (CI precedes Sandbox).
        # Derive the exact remainder from the actual committed supplier orders.
        pending = purchase["total"] - sum(o["total_cents"] for o in before["orders"].values())
        child = (
            await page(
                "correct",
                request_id=parent["id"],
                mode="form",
                mobile=True,
                purchase={**purchase, "total": pending},
            )
        )["submission"]
        live.request_ids.append(child["id"])
        for gate in ("procurement", "finance"):
            await page("approve", "lead", child["id"])
            await live.until(child["id"], "awaiting_approval", gate)
            assert c["store"].snapshot(c["tenant"]) == before
        await page("approve", "finance", child["id"])
        final = await live.until(child["id"], "succeeded")
        observed = await page("observe", request_id=child["id"], statusText="已完成", mobile=True)
        state = c["store"].snapshot(c["tenant"])
        assert len(state["orders"]) == len(state["seats"]) == 2
        assert state["balance_cents"] == before["balance_cents"] - pending
        for collection in ("users", "mailboxes", "members", "tickets", "orders", "seats"):
            assert all(state[collection][key] == value for key, value in before[collection].items())
        account = await ledger(c)
        assert account["journal_total_cents"] == state["balance_cents"]
        assert len([i for i in account["items"] if i["entry_type"] == "purchase"]) == 2
        events = [
            line
            for log in live.output.glob("worker*.log")
            for line in log.read_text(encoding="utf-8").splitlines()
            if "mcp_" in line
        ]
        assert any("mcp_tool_completed tool=money.bind_seat status=201" in line for line in events)
        live.report(
            dict(
                result="passed",
                boundary=boundary,
                original=current,
                final=final,
                observed=observed,
                ledger=account,
                mcp_events=events,
                retained_state=before,
            )
        )
    finally:
        await live.close()


async def test_real_aggregate_demand_onboarding_correction_pages(procurement):
    c = procurement
    await prepare_template(c)
    for person in ("emp", "peer"):
        await prepare_person(c, person, username="aggregate_page_" + person)
    live = ProcurementApplication(c)

    async def page(action, actor="emp", request_id=None, **kwargs):
        return await LiveApplication.browser(live, action, actor, request_id, **kwargs)

    purpose = "两人入职整单页面需求"
    try:
        await live.start()
        demand = (
            await live.browser(
                "submit",
                "hr",
                purpose=purpose,
                onboardingPersonIds=["emp", "peer"],
                lines=[dict(item_id="sandbox-seat", quantity=2)],
            )
        )["submission"]
        live.request_ids.append(demand["id"])
        for actor in ("lead", "finance"):
            await live.browser("approve", actor, demand["id"], purpose=purpose)
            await live.until(
                demand["id"],
                "awaiting_approval" if actor == "lead" else "blocked",
                "finance" if actor == "lead" else None,
                actor="hr",
            )
        paid = c["store"].snapshot(c["tenant"])
        parent = (await page("submit", mode="form", demandRequestId=demand["id"]))["submission"]
        live.request_ids.append(parent["id"])
        await page("return_correction", "lead", parent["id"])
        child = (
            await page(
                "correct",
                request_id=parent["id"],
                mode="form",
                mobile=True,
                demandRequestId=demand["id"],
            )
        )["submission"]
        live.request_ids.append(child["id"])
        assert child["snapshot"]["procurement"]["source_demand"]["request_id"] == demand["id"]
        for actor, gate in (("lead", "procurement"), ("lead", "finance"), ("finance", None)):
            await page("approve", actor, child["id"])
            await live.until(child["id"], "awaiting_approval" if gate else "succeeded", gate)
        final = await page(
            "observe",
            request_id=child["id"],
            statusText="已完成",
            mobile=True,
            bodyText="¥9,998.00",
        )
        state = c["store"].snapshot(c["tenant"])
        assert state["orders"] == paid["orders"] and state["balance_cents"] == paid["balance_cents"]
        assert len(state["seats"]) == 1
        live.report(
            dict(
                result="passed",
                demand=demand,
                correction=child,
                final=final,
                ledger=await ledger(c),
            )
        )
    finally:
        await live.close()
