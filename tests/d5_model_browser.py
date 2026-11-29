"""Paid model suggestions flow into original P5/P7 confirmation, approvals and worker."""

import json
import os
from decimal import Decimal

import pytest
from apps.api.settings import Settings
from scripts.d5_budget import BUDGET_ID, BUDGET_USD, ROUND_USD, budget

from tests.d5_browser_acceptance import page
from tests.p7_browser_acceptance import ProcurementApplication
from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p5_onboarding_integration import prepare_person, prepare_template
from tests.test_p7_procurement_integration import ledger, procurement

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration


class ModelApplication(ProcurementApplication):
    def __init__(self, c):
        super().__init__(c)
        providers = []
        for provider in Settings().planning_providers:
            value = provider.model_dump(mode="json")
            value["api_key"] = provider.api_key.get_secret_value()
            providers.append(value)
        self.env.update(
            PLANNING_PROVIDERS=json.dumps(providers),
            ASSISTANT_MODEL_ENABLED="true",
            ASSISTANT_BUDGET_ID=BUDGET_ID,
            ASSISTANT_BUDGET_USD=str(BUDGET_USD),
            ASSISTANT_ROUND_USD=str(ROUND_USD),
            CASEFLOW_D5_API_PORT=str(self.port),
            MOCKCORP_PROVIDER_GRANT_SECRET=c["holder"][0].provider_grant_secret.get_secret_value(),
        )

    def spawn(self, label, code):
        if label.startswith("api"):
            code = (
                "import runpy; runpy.run_module('tests.d5_model_api_process',run_name='__main__')"
            )
        return super().spawn(label, code)

    def report(self, body):
        def redact(value):
            if isinstance(value, dict):
                return {
                    k: "<opaque confirmation omitted>"
                    if k in {"quote", "auto_confirmation", "credential"} and isinstance(v, str)
                    else redact(v)
                    for k, v in value.items()
                }
            if isinstance(value, list):
                return [redact(v) for v in value]
            return value

        super().report(redact(body))


@pytest.mark.parametrize("purchase", [False, True], ids=["normal", "high_purchase"])
async def test_model_driven_onboarding_browser(procurement, purchase):
    assert os.environ.get("CASEFLOW_D5_SMOKE_APPROVED") == "yes"
    budget().update(claim=True)
    c = procurement
    await prepare_template(c)
    await prepare_person(c, "emp", username="d5_model_" + ("paid" if purchase else "normal"))
    live = ModelApplication(c)
    stages = {}
    result = None
    try:
        await live.start()
        stages["before_model"] = c["store"].snapshot(c["tenant"])
        goal = (
            "请为 Trusted emp 办理入职账号、邮箱和岗位资源。先查询当前范围 HR 记录，"
            "再查询该人员岗位模板，根据实际依据提出入职候选。"
            + (
                "附带采购沙箱环境席位、持续集成席位，各一个，用途为入职开发环境。"
                if purchase
                else ""
            )
            + "现在只查询与建议，不提交或执行，不编造人事资料。"
        )
        suggested = await page(live, "model_suggest", goal=goal)
        result = suggested["model_run"]
        live.report(dict(result="model_observed", model_run=result, stages=stages))
        assert result["mode"] == "model" and result["status"] == "completed"
        assert result["usage"]["known"] and 1 <= result["usage"]["model_calls"] <= 3
        assert Decimal(result["usage"]["reserved_usd"]) <= Decimal(".06")
        assert all(r["protocol"] == "validated" for r in result["result"]["model_responses"])
        decision = result["result"]["decision"]
        candidate = decision["candidate"]
        assert candidate["action"] == "prepare_onboarding" and not candidate["executable"]
        assert candidate["requires_explicit_proposal_confirmation"]
        tools = [o["tool"] for o in result["result"]["observations"]]
        assert "people" in tools and "templates" in tools
        expected_items = ["ci-seat", "sandbox-seat"] if purchase else []
        assert (
            sorted(f["value"] for f in decision["facts"] if f["field"] == "item") == expected_items
        )
        stages["after_model"] = c["store"].snapshot(c["tenant"])
        assert stages["after_model"] == stages["before_model"]
        prepared = await page(
            live,
            "prepare_model",
            hash=suggested["hash"],
            modelPeople=["emp"],
            modelItems=expected_items,
            modelTurn=result["turn_key"],
        )
        assert prepared["draft"]["model_source"]["evidence"] == candidate["evidence"]
        if purchase:
            assert (
                prepared["proposal_input"]["request"]["procurement"]["expected_total_cents"]
                == 505400
            )
            assert all(
                line["has_supplier_quote"]
                for line in prepared["proposal_input"]["request"]["procurement"]["lines"]
            )
        stages["before_confirmation"] = c["store"].snapshot(c["tenant"])
        assert stages["before_confirmation"] == stages["before_model"]
        submitted = await page(live, "submit", hash=prepared["hash"], mobile=True)
        rid = submitted["submission"]["id"]
        live.request_ids.append(rid)
        stages["after_submission"] = c["store"].snapshot(c["tenant"])
        assert stages["after_submission"] == stages["before_model"]
        await page(live, "approve", actor="lead", hash="#request/" + rid)
        if purchase:
            await live.until(rid, "awaiting_approval", "procurement", actor="hr")
            await page(live, "approve", actor="lead", hash="#request/" + rid)
            await live.until(rid, "awaiting_approval", "finance", actor="hr")
            await c["jobs"].run(rid)
            stages["manager_only_worker_ran"] = c["store"].snapshot(c["tenant"])
            for key in ["orders", "seats", "balance_cents"]:
                assert stages["manager_only_worker_ran"][key] == stages["before_model"][key]
            await page(live, "approve", actor="finance", hash="#request/" + rid)
        final = await live.until(rid, "succeeded", actor="hr")
        await page(
            live,
            "result",
            hash=prepared["hash"],
            mobile=True,
            expectedRecipient="emp" if purchase else None,
        )
        stages["final"] = state = c["store"].snapshot(c["tenant"])
        for key in ["users", "mailboxes", "members", "tickets"]:
            assert len(state[key]) == len(stages["before_model"][key]) + 1
        assert len(state["orders"]) == len(state["seats"]) == (2 if purchase else 0)
        assert state["balance_cents"] == stages["before_model"]["balance_cents"] - (
            505400 if purchase else 0
        )
        if purchase:
            assert {d["person_id"] for d in final["procurement_result"]["deliveries"]} == {"emp"}
        receipts = []
        async with c["service"].connection() as conn:
            for step in final["execution"]["steps"]:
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
                    dict(
                        key=step["key"],
                        operation=step["operation"],
                        id=step["result"]["id"],
                        status_code=201,
                    )
                )
        account = await ledger(c)
        assert account["journal_total_cents"] == state["balance_cents"]
        events = await live.client.get(f"/v1/approval-requests/{rid}/events", headers=auth("hr"))
        assert events.status_code == 200
        await c["jobs"].run(rid)
        assert c["store"].snapshot(c["tenant"]) == state
        live.report(
            dict(
                result="passed",
                case_id="high_purchase" if purchase else "normal",
                batch=os.environ["CASEFLOW_D5_BATCH"],
                model_run=result,
                model_to_form=prepared["model_to_form"],
                draft=prepared["draft"],
                proposal_input=prepared["proposal_input"],
                final=final,
                stages=stages,
                receipts=receipts,
                ledger=account,
                approval_events=events.json(),
                budget=budget().update(),
                business_response_interception=False,
            )
        )
    except BaseException as exc:
        live.report(
            dict(
                result="failed",
                case_id="high_purchase" if purchase else "normal",
                batch=os.environ["CASEFLOW_D5_BATCH"],
                model_run=result,
                stages={**stages, "on_failure": c["store"].snapshot(c["tenant"])},
                error_type=type(exc).__name__,
                budget=budget().update(),
                business_response_interception=False,
            )
        )
        raise
    finally:
        await live.close()
