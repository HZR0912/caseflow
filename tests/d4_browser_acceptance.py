"""D4 actual Edge/API/OPA/PG/worker/MockCorp; deterministic structured interface."""

import asyncio
import json
import os
import shutil
import subprocess

import pytest

from tests.p7_browser_acceptance import ProcurementApplication
from tests.test_p0_p1_http_closure import closed, opa_server
from tests.test_p7_procurement_integration import ledger, procurement

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration


class D4Application(ProcurementApplication):
    async def start_supplier(self):
        self.env["CASEFLOW_D4_SUPPLIER_PORT"] = str(self.supplier_port)
        self.supplier = self.spawn(
            "supplier-d4",
            "import runpy; runpy.run_module('tests.d4_supplier_process',run_name='__main__')",
        )
        for _ in range(150):
            assert self.supplier.poll() is None, str(self.output)
            try:
                if (
                    await self.client.get(self.env["MOCKCORP_URL"] + "/healthz")
                ).status_code == 200:
                    return
            except Exception:
                pass
            await asyncio.sleep(0.1)
        raise AssertionError("D4 supplier startup failed: " + str(self.output))


async def browser(live, action, **kwargs):
    output = live.output / f"d4-{live.browser_count:02}-{action}"
    live.browser_count += 1
    runtime = live.output / "browser-runtime"
    runtime.mkdir(exist_ok=True)
    result = await asyncio.to_thread(
        subprocess.run,
        [shutil.which("node"), "scripts/d4_browser_acceptance.mjs"],
        env={
            **live.env,
            "CASEFLOW_D4_BROWSER": json.dumps(
                {"baseUrl": live.url, "output": str(output), "action": action, **kwargs}
            ),
            "TMP": str(runtime),
            "TEMP": str(runtime),
        },
        capture_output=True,
        encoding="utf-8",
        timeout=100,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    (output / "stdout.log").write_text(result.stdout, encoding="utf-8")
    (output / "stderr.log").write_text(result.stderr, encoding="utf-8")
    assert result.returncode == 0, result.stderr + str(output)
    return json.loads((output / "network-and-result.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    "mode", ["low", "high", "two_lines", "reuse", "expired", "partial", "price"]
)
async def test_assistant_real_procurement_pages(procurement, mode):
    c = procurement
    live = D4Application(c)
    # Same buyer/provider trust setting as docker-compose, synthetic isolated secret only.
    live.env["MOCKCORP_PROVIDER_GRANT_SECRET"] = c["holder"][
        0
    ].provider_grant_secret.get_secret_value()
    if mode == "price":
        live.env["MOCKCORP_TRANSPORT"] = "http"
    try:
        await live.start()
        parent = None
        if mode in {"reuse", "partial"}:
            # Actual existing page buys stock; assistant subsequently delivers that paid stock.
            parent = (
                await live.browser(
                    "submit",
                    actor="hr" if mode == "partial" else "emp",
                    purpose="原已付待交付许可",
                    lines=(
                        [
                            dict(item_id="ci-seat", quantity=1, assignee_ids=["emp"]),
                            dict(item_id="sandbox-seat", quantity=2, assignee_ids=[]),
                        ]
                        if mode == "partial"
                        else [dict(item_id="ci-seat", quantity=2, assignee_ids=[])]
                    ),
                )
            )["submission"]
            await live.browser("approve", "lead", parent["id"], purpose="原已付待交付许可")
            if mode == "partial":
                await live.until(parent["id"], "awaiting_approval", "finance", actor="hr")
                await c["jobs"].run(parent["id"])
                assert not c["store"].snapshot(c["tenant"])["orders"]
                await live.browser("approve", "finance", parent["id"], purpose="原已付待交付许可")
            await live.until(parent["id"], "blocked", actor="hr" if mode == "partial" else "emp")
            if mode == "partial":
                await live.browser(
                    "return_correction", "finance", parent["id"], purpose="原已付待交付许可"
                )
        actor = "hr" if mode in {"high", "two_lines", "partial"} else "emp"
        lines = [
            dict(
                item_id="design-seat" if mode == "high" else "ci-seat",
                quantity=2 if mode == "high" else 1,
                assignee_ids=["emp", "peer"] if mode == "high" else ["emp"],
            )
        ]
        if mode == "two_lines":
            lines.append(dict(item_id="observability-seat", quantity=1, assignee_ids=["peer"]))
        if mode == "partial":
            lines = [
                dict(item_id="ci-seat", quantity=1, assignee_ids=["emp"]),
                dict(item_id="sandbox-seat", quantity=2, assignee_ids=["emp", "peer"]),
            ]
        purpose = "为两位同事准备设计工具" if mode == "high" else "为同事准备研发工具"
        before = c["store"].snapshot(c["tenant"])
        proposed = await browser(
            live,
            "prepare",
            actor=actor,
            goal=purpose,
            purpose=purpose,
            lines=lines,
            revisionOf=parent["id"] if parent else None,
        )
        assert c["store"].snapshot(c["tenant"]) == before
        if mode == "two_lines":
            proposed = await browser(
                live,
                "prepare",
                actor=actor,
                hash=proposed["hash"],
                goal="修改第二项商品为 sandbox-seat，仍为同一使用人",
                purpose=purpose,
                lines=[lines[0], dict(item_id="sandbox-seat", quantity=1, assignee_ids=["peer"])],
            )
            assert "变化" in proposed["revision"] and "版本 2" in proposed["revision"]
        if mode in {"expired", "price"}:
            if mode == "expired":
                live.supplier_clock.write_text("7200", encoding="utf-8")
            else:
                live.stop(live.supplier)
                live.env["CASEFLOW_D4_CI_PRICE"] = "5600"
                await live.start_supplier()
            await browser(live, "confirm_blocked", hash=proposed["hash"])
            assert c["store"].snapshot(c["tenant"]) == before
            live.supplier_clock.write_text("0", encoding="utf-8")
            proposed = await browser(
                live,
                "prepare",
                hash=proposed["hash"],
                goal="原报价过期，重新查证报价和版本",
                purpose=purpose,
                lines=lines,
            )
            if mode == "price":
                assert "56.00" in proposed["revision"]
        submitted = await browser(
            live, "submit", actor=actor, hash=proposed["hash"], mobile=mode == "reuse"
        )
        rid = submitted["submission"]["id"]
        live.request_ids.append(rid)
        await live.browser("approve", "lead", rid, purpose=purpose)
        high = mode in {"high", "two_lines", "partial"}
        if high:
            await live.until(rid, "awaiting_approval", "finance", actor=actor)
            # Force an additional actual worker pass after gate one.
            await c["jobs"].run(rid)
            assert c["store"].snapshot(c["tenant"]) == before
            await live.browser("approve", "finance", rid, purpose=purpose)
        final = await live.until(rid, "succeeded", actor=actor)
        await browser(live, "result", actor=actor, hash=proposed["hash"], mobile=True)
        state = c["store"].snapshot(c["tenant"])
        account = await ledger(c)
        assert final["procurement_result"]["status"] == "delivered"
        assert account["journal_total_cents"] == state["balance_cents"]
        receipts = []
        async with c["service"].connection() as conn:
            for step in final["execution"]["steps"]:
                if step["operation"] not in {"money.create_order", "money.bind_seat"}:
                    continue
                assert step["status"] == "succeeded" and step.get("outcome_unknown") is not True
                receipt = await (
                    await conn.execute(
                        "SELECT status_code,response FROM mockcorp_receipts "
                        "WHERE tenant=%s AND key=%s",
                        (c["tenant"], step["key"]),
                    )
                ).fetchone()
                assert receipt and receipt["status_code"] == 201
                assert receipt["response"]["operation"] == step["operation"]
                assert receipt["response"]["result"]["id"] == step["result"]["id"]
                receipts.append(
                    {
                        "key": step["key"],
                        "operation": step["operation"],
                        "id": step["result"]["id"],
                        "status_code": 201,
                    }
                )
        for delivery in final["procurement_result"]["deliveries"]:
            assert delivery["person_id"] and state["seats"][delivery["seat_id"]]["active"]
        if mode in {"reuse", "partial"}:
            assert state["balance_cents"] == before["balance_cents"]
            assert state["orders"] == before["orders"]
        else:
            assert len(state["orders"]) == len(lines)
        live.report(
            {
                "mode": mode,
                "result": "passed",
                "final": final,
                "ledger": account,
                "receipts": receipts,
                "state": state,
                "model": "structured; zero calls",
            }
        )
    finally:
        await live.close()
