"""Review probe: per-case deterministic artifact for the two D3 observation branches.

This is NOT real-model evidence. It uses the explicit ScriptedModel double and the
same isolated PostgreSQL / real OPA / ASGI stack as the integration suite. The JSON
line printed per case is field-compatible with the paid smoke's artifact, so the
authorized real run can be compared one-to-one.

Run (never part of default collection; kept under tests/ so tests/conftest.py fixtures load):
    python -m scripts.verify_integration tests/d3_observation_ready_20261107.py -v -s
"""

import json
from uuid import uuid4

import pytest

from tests.test_d3_assistant_integration import (
    ScriptedModel,
    dynamic,
    input_turn,
    install,
    new,
    ok,
    run,
)
from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p7_procurement_integration import procurement, quote

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration

INSTRUCTION = (
    "请先查询 ci-seat 商品，再查其可复用许可。若查到可用许可，建议优先复用；"
    "若查证没有可用许可，建议下一步取得报价，本轮不要实际询价。不要提交申请。"
)


def artifact(case, result, before, c):
    payload = result["result"] or {}
    decision = payload.get("decision") or {}
    candidate = decision.get("candidate") or {}
    trace = [
        {
            "ref": observation.get("ref"),
            "tool": (observation.get("query") or {}).get("tool"),
            "query": (observation.get("query") or {}).get("query"),
            "target_ref": (observation.get("query") or {}).get("ref"),
            "complete": observation.get("complete"),
            "item_count": len(observation.get("items") or []),
        }
        for observation in payload.get("observations") or []
    ]
    return {
        "case": case,
        "substitute": "explicit ScriptedModel (paid=False, mode=test_model)",
        "mode": result["mode"],
        "provider": result["provider"],
        "model": result["model"],
        "usage": result["usage"],
        "status": result["status"],
        "reason": payload.get("reason"),
        "diagnostic": payload.get("diagnostic"),
        "observations": trace,
        "model_next_step": {
            "action": candidate.get("action"),
            "summary": candidate.get("summary"),
            "evidence": candidate.get("evidence"),
        },
        "server_verdict": {
            "candidate_executable": candidate.get("executable"),
            "requires_explicit_proposal_confirmation": candidate.get(
                "requires_explicit_proposal_confirmation"
            ),
        },
        "business_snapshot_unchanged": c["store"].snapshot(c["tenant"]) == before,
    }


async def seed_license(c):
    from apps.mockcorp.service import MockCorp

    token = ok(await quote(c, "ci-seat", 2))["quote"]
    created = MockCorp(c["store"], c["store"].settings).execute(
        c["tenant"],
        "money.create_order",
        {"item": "ci-seat", "quantity": 2, "unit_price_cents": 5500, "quote": token},
        key="d3-observation-ready-" + uuid4().hex,
        actor="seed:isolated-test",
    )
    assert created.status == 201, created.body
    ok(
        await c["client"].put(
            "/v1/assets/metadata",
            headers=auth("security"),
            json={
                "system": "money",
                "resource_id": created.body["result"]["id"],
                "department_id": "front",
                "expected_version": 0,
                "facts": {
                    "currency": "CNY",
                    "cost_department_id": "front",
                    "subscription_status": "active",
                    "renewal": "unknown",
                    "costs_complete": False,
                },
            },
        )
    )


@pytest.mark.parametrize("has_license", [False, True])
async def test_observation_artifact_matches_paid_smoke_shape(procurement, has_license):
    c = procurement
    if has_license:
        await seed_license(c)
    before = c["store"].snapshot(c["tenant"])
    model = ScriptedModel(dynamic)
    install(c, model)
    sid = await new(c, "procurement")
    body = await input_turn(c, sid, content=INSTRUCTION)
    result = await run(c, sid, body)
    case = "reuse" if has_license else "empty"
    print(json.dumps(artifact(case, result, before, c), ensure_ascii=False), flush=True)
    expected = "reuse_license" if has_license else "request_quote"
    assert result["mode"] == "test_model" and result["status"] == "completed", result
    assert result["result"]["decision"]["candidate"]["action"] == expected
    assert result["result"]["decision"]["candidate"]["executable"] is False
    assert result["usage"]["model_calls"] == 3 and result["usage"]["tool_calls"] == 2
    assert [e["tool"] for e in (result["result"]["observations"] or [])] == ["catalog", "licenses"]
    assert c["store"].snapshot(c["tenant"]) == before
    async with c["service"].connection() as conn:
        count = (
            await (
                await conn.execute(
                    "SELECT count(*) AS n FROM approval_requests WHERE tenant=%s", (c["tenant"],)
                )
            ).fetchone()
        )["n"]
    assert count == 0
    print(json.dumps({"case": case, "approval_requests_in_tenant": count}), flush=True)
