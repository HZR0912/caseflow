"""Two D7 paid samples through actual browser + local HTTP API + PG/OPA/worker/MockCorp.

The same model response supplies the API contract evidence and the subsequent
browser business flow. These are overlapping evidence categories, not eight runs.
"""

import json
import os
from decimal import Decimal

import pytest
from apps.api.settings import Settings
from scripts.d7_budget import BUDGET_ID, BUDGET_USD, ROUND_USD

from tests.d4_browser_acceptance import D4Application, browser
from tests.d4_model_smoke import GOALS, approval_count, evidence, goal_instruction
from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p7_procurement_integration import ledger, procurement

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration


class ModelApplication(D4Application):
    def __init__(self, c):
        super().__init__(c)
        real = Settings()
        providers = []
        for provider in real.planning_providers:
            value = provider.model_dump(mode="json")
            value["api_key"] = provider.api_key.get_secret_value()
            providers.append(value)
        self.env.update(
            PLANNING_PROVIDERS=json.dumps(providers),
            ASSISTANT_MODEL_ENABLED="true",
            ASSISTANT_BUDGET_ID=BUDGET_ID,
            ASSISTANT_BUDGET_USD=str(BUDGET_USD),
            ASSISTANT_ROUND_USD=str(ROUND_USD),
            CASEFLOW_D7_API_PORT=str(self.port),
            MOCKCORP_PROVIDER_GRANT_SECRET=c["holder"][0].provider_grant_secret.get_secret_value(),
        )

    def spawn(self, label, code):
        if label == "api":
            code = (
                "import runpy; runpy.run_module('tests.d7_model_api_process',run_name='__main__')"
            )
        return super().spawn(label, code)


def save_evidence(value):
    from pathlib import Path
    from uuid import uuid4

    output = Path("tmp/d7-20261109/model-evidence")
    output.mkdir(exist_ok=True)
    (output / (uuid4().hex + ".json")).write_text(
        json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def redact(value):
    if isinstance(value, dict):
        return {
            key: "<opaque business confirmation omitted>"
            if key in {"quote", "auto_confirmation", "credential"} and isinstance(v, str)
            else redact(v)
            for key, v in value.items()
        }
    if isinstance(value, list):
        return [redact(v) for v in value]
    return value


@pytest.mark.parametrize("has_license", [False, True], ids=["empty", "reuse"])
async def test_d7_real_model_summary_link_and_procurement(procurement, has_license):
    goal_index, goal = GOALS[0]
    assert os.environ.get("CASEFLOW_D7_SMOKE_APPROVED") == "yes"
    c = procurement
    live = ModelApplication(c)
    try:
        await live.start()
        parent = None
        if has_license:
            parent = (
                await live.browser(
                    "submit",
                    purpose="原已付待交付许可",
                    lines=[dict(item_id="ci-seat", quantity=2, assignee_ids=[])],
                )
            )["submission"]
            await live.browser("approve", "lead", parent["id"], purpose="原已付待交付许可")
            await live.until(parent["id"], "blocked")
        before = c["store"].snapshot(c["tenant"])
        count = await approval_count(c)
        stages = {"before_model": before}
        suggested = await browser(live, "model_suggest", goal=goal_instruction(goal))
        result = suggested["model_run"]
        after_model = c["store"].snapshot(c["tenant"])
        save_evidence(
            evidence(
                goal_index, has_license, result, before, after_model, count, await approval_count(c)
            )
        )
        assert result["mode"] == "model" and result["status"] == "completed"
        assert result["usage"]["known"] and 1 <= result["usage"]["model_calls"] <= 3
        assert Decimal(result["usage"]["reserved_usd"]) <= Decimal(".06")
        assert all(r["protocol"] == "validated" for r in result["result"]["model_responses"])
        decision = result["result"]["decision"]
        candidate, draft = decision["candidate"], decision["procurement_draft"]
        assert candidate["action"] == ("reuse_license" if has_license else "request_quote")
        assert candidate["executable"] is False
        assert candidate["requires_explicit_proposal_confirmation"] is True
        assert draft["item_ids"] == ["ci-seat"] and draft["quantity"] == 1
        assert draft["purpose"] in goal and draft["assignee_ids"] == []
        assert before == after_model and await approval_count(c) == count
        stages["after_model"] = after_model
        prepared = await browser(
            live,
            "prepare_model",
            hash=suggested["hash"],
            modelDraft=draft,
            people=["emp"],
            revisionOf=parent["id"] if parent else None,
        )
        assert prepared["proposal_status"] == 200
        lines = prepared["proposal_input"]["request"]["lines"]
        if has_license:
            sources = {
                item["ref"]: item["data"]
                for observation in result["result"]["observations"]
                for item in observation["items"]
            }
            license_ref = candidate["lines"][0]["licenses"][0]["source"]
            assert lines[0]["reuse_order_id"] == sources[license_ref]["order_id"]
            assert not lines[0]["has_supplier_quote"]
        else:
            assert lines[0]["has_supplier_quote"]
        assert c["store"].snapshot(c["tenant"]) == before and await approval_count(c) == count
        stages["after_proposal_before_confirmation"] = c["store"].snapshot(c["tenant"])
        submitted = await browser(live, "submit", hash=prepared["hash"], mobile=has_license)
        rid = submitted["submission"]["id"]
        live.request_ids.append(rid)
        assert c["store"].snapshot(c["tenant"]) == before
        stages["after_confirmation_submission"] = c["store"].snapshot(c["tenant"])
        await live.browser("approve", "lead", rid, purpose=draft["purpose"])
        final = await live.until(rid, "succeeded")
        await browser(live, "result", hash=prepared["hash"], mobile=True)
        sid = prepared["hash"].split("/")[-1]
        link = await live.client.get(
            f"/v1/workspace/requests/{rid}/assistant-link", headers=auth("emp")
        )
        assert link.status_code == 200 and link.json()["conversation_id"] == sid
        reviewer = await live.client.get(
            f"/v1/workspace/requests/{rid}/assistant-link", headers=auth("lead")
        )
        assert reviewer.status_code == 200 and reviewer.json()["conversation_id"] is None
        assert final["business"]["financials"]["version_payable_cents"] == (
            0 if has_license else 5500
        )
        assert final["business"]["delivery"]["delivered_seats"] == 1
        state, account = c["store"].snapshot(c["tenant"]), await ledger(c)
        assert final["procurement_result"]["status"] == "delivered"
        assert final["procurement_result"]["delivered_seats"] == 1
        assert account["journal_total_cents"] == state["balance_cents"]
        assert len(state["seats"]) == len(before["seats"]) + 1
        assert len(state["orders"]) == len(before["orders"]) + (0 if has_license else 1)
        assert state["balance_cents"] == before["balance_cents"] - (0 if has_license else 5500)
        receipts = []
        async with c["service"].connection() as conn:
            for step in final["execution"]["steps"]:
                if step["operation"] not in {"money.create_order", "money.bind_seat"}:
                    continue
                row = await (
                    await conn.execute(
                        "SELECT status_code,response FROM mockcorp_receipts "
                        "WHERE tenant=%s AND key=%s",
                        (c["tenant"], step["key"]),
                    )
                ).fetchone()
                assert row and row["status_code"] == 201 and step["status"] == "succeeded"
                assert row["response"]["result"]["id"] == step["result"]["id"]
                receipts.append(
                    {
                        "key": step["key"],
                        "operation": step["operation"],
                        "id": step["result"]["id"],
                        "status_code": 201,
                    }
                )
        assert len(receipts) == (1 if has_license else 2)
        events = await live.client.get(f"/v1/approval-requests/{rid}/events", headers=auth("emp"))
        assert events.status_code == 200 and events.json()["items"]
        await c["jobs"].run(rid)
        assert c["store"].snapshot(c["tenant"]) == state
        stages["final"] = state
        live.report(
            redact(
                {
                    "case": f"goal{goal_index}-{'reuse' if has_license else 'empty'}",
                    "result": "passed",
                    "model_run": result,
                    "model_to_form": prepared["model_to_form"],
                    "proposal_input": prepared["proposal_input"],
                    "request_id": rid,
                    "stages": stages,
                    "final": final,
                    "ledger": account,
                    "receipts": receipts,
                    "approval_events": events.json(),
                    "business_response_interception": False,
                    "batch": os.environ["CASEFLOW_D7_BATCH"],
                }
            )
        )
    finally:
        await live.close()
