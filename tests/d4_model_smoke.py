"""Paid samples are opt-in and share an append-only fee ledger with every D4 model run.

Call count is not capped (user authorization 2026-11-07); the fee group remains
USD 0.24 total / USD 0.06 per round and every failed request stays charged.
"""

import json
import os
from decimal import Decimal
from pathlib import Path

import pytest
from apps.api.settings import Settings
from scripts.d4_budget import BUDGET_ID, BUDGET_USD, ROUND_USD, BudgetedModel

from tests.test_d3_assistant_integration import input_turn, install, new, run
from tests.test_p0_p1_http_closure import closed, opa_server
from tests.test_p7_completion_integration import purchased_unassigned
from tests.test_p7_procurement_integration import procurement

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration


GOALS = [
    (1, "为一位同事准备 ci-seat 研发工具"),
    (2, "准备一席 ci-seat，查证真实商品和许可"),
]


def goal_instruction(goal):
    return (
        goal + "。首个目录查询必须使用空参数列出全部当前目录，不要先用自然语言或商品关键词搜索；"
        "取得商品观察条目 ref 后，再用该条目 ref（不要用观察组 ref）查询可复用许可。"
        "若查到可用许可，建议优先复用；若许可为空，建议下一步取得报价，本轮不要实际询价。"
        "查询步骤只含 queries，不要同轮给出候选或结论；查证完成后的结论步骤 queries 必须为空。"
        "采购结论必须同时给出 procurement_goal，quantity_text 和 purpose_text 必须逐字来自"
        "本轮用户原文，items 只能引用本轮真实商品 ref，people 没有明确观察时留空。"
        "采购结论的 facts 必须为空，不要把未保存的 quantity/purpose 伪装成 user facts。"
        "候选只能引用本轮真实观察到的 ref，不要提交申请。"
    )


def evidence(goal_index, has_license, result, before, after, requests_before, requests_after):
    payload = result.get("result") or {}
    decision = payload.get("decision") or {}
    candidate = decision.get("candidate") or {}
    last = (payload.get("model_responses") or [{}])[-1]
    return {
        "case": f"goal{goal_index}-{'reuse' if has_license else 'empty'}",
        "goal_index": goal_index,
        "has_license": has_license,
        "mode": result["mode"],
        "status": result["status"],
        "provider": result["provider"],
        "model": result["model"],
        "usage": result["usage"],
        "reason": payload.get("reason"),
        "diagnostic": payload.get("diagnostic"),
        "observations": [
            {
                "ref": o["ref"],
                "tool": o["tool"],
                "target_ref": (o.get("query") or {}).get("ref"),
                "complete": o["complete"],
                "item_count": len(o["items"]),
            }
            for o in payload.get("observations", [])
        ],
        "model_responses": payload.get("model_responses", []),
        "model_next_step": {
            "action": last.get("candidate_action", candidate.get("action")),
            "evidence": last.get("evidence", candidate.get("evidence")),
        },
        "candidate": candidate,
        "procurement_draft": decision.get("procurement_draft"),
        "server_verdict": {
            "mode": result["mode"],
            "status": result["status"],
            "reason": payload.get("reason"),
            "decision_accepted": payload.get("decision") is not None,
            "candidate_executable": candidate.get("executable"),
            "requires_explicit_proposal_confirmation": candidate.get(
                "requires_explicit_proposal_confirmation"
            ),
        },
        "business_snapshot_unchanged": before == after,
        "business_fields_unchanged": {
            k: before.get(k) == after.get(k) for k in before.keys() | after.keys()
        },
        "approval_requests_before": requests_before,
        "approval_requests_after": requests_after,
    }


def save_evidence(payload):
    target = os.environ.get("CASEFLOW_D4_EVIDENCE_DIR")
    if target:
        root = Path(target)
        root.mkdir(parents=True, exist_ok=True)
        path = root / (payload["case"] + ".json")
        assert not path.exists(), f"refusing to overwrite prior evidence: {path}"
        with path.open("x", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
    print(json.dumps(payload, ensure_ascii=False), flush=True)


async def approval_count(c):
    async with c["service"].connection() as conn:
        return (
            await (
                await conn.execute(
                    "SELECT count(*) AS n FROM approval_requests WHERE tenant=%s", (c["tenant"],)
                )
            ).fetchone()
        )["n"]


@pytest.mark.parametrize("has_license", [False, True], ids=["empty", "reuse"])
@pytest.mark.parametrize(
    "goal_index,goal",
    GOALS,
    ids=["goal1", "goal2"],
)
async def test_real_procurement_model(procurement, has_license, goal_index, goal):
    assert os.environ.get("CASEFLOW_D4_SMOKE_APPROVED") == "yes"
    real = Settings()
    c = procurement
    settings = c["holder"][0]
    settings.planning_providers = real.planning_providers
    settings.assistant_model_enabled = True
    settings.assistant_budget_id = BUDGET_ID
    settings.assistant_budget_usd = float(BUDGET_USD)
    settings.assistant_round_usd = ROUND_USD
    model = BudgetedModel(settings)
    assert model.readiness() is None
    install(c, model)
    if has_license:
        await purchased_unassigned(c)
    before = c["store"].snapshot(c["tenant"])
    requests_before = await approval_count(c)
    sid = await new(c, "procurement")
    # Same instruction pattern proven on D3 r5: record the catalog item's own ref,
    # keep queries and conclusions in separate steps, cite only observed refs.
    body = await input_turn(
        c,
        sid,
        content=goal_instruction(goal),
    )
    result = await run(c, sid, body)
    after = c["store"].snapshot(c["tenant"])
    requests_after = await approval_count(c)
    save_evidence(
        evidence(goal_index, has_license, result, before, after, requests_before, requests_after)
    )
    assert result["mode"] == "model" and result["status"] == "completed", result
    usage = result["usage"]
    assert usage["known"] and 1 <= usage["model_calls"] <= 3
    assert Decimal(usage["reserved_usd"]) > 0
    decision = result["result"]["decision"]
    assert decision and decision.get("candidate"), decision
    assert decision["procurement_draft"]["item_ids"] == ["ci-seat"]
    assert decision["procurement_draft"]["quantity"] == 1
    action = decision["candidate"]["action"]
    assert action in (
        {"reuse_license"} if has_license else {"request_quote", "prepare_procurement"}
    )
    assert decision["candidate"]["executable"] is False
    assert decision["candidate"]["requires_explicit_proposal_confirmation"] is True
    assert after == before
    assert requests_after == requests_before
