"""Synthetic HTTP model responses, real PG/OPA and business reads; zero paid calls."""

import json
import os
from pathlib import Path
from time import perf_counter

import httpx
import pytest
from scripts.d3_smoke_evidence import artifact, save_artifact

from tests.d3_observation_ready_20261107 import seed_license
from tests.test_d3_assistant_integration import input_turn, install, new, paid_model, run
from tests.test_p0_p1_http_closure import closed, opa_server
from tests.test_p7_procurement_integration import procurement

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration


@pytest.mark.parametrize("has_license", [False, True])
@pytest.mark.parametrize("invalid", [False, True])
async def test_both_observation_branches_and_invalid_final_response(
    procurement, has_license, invalid, tmp_path
):
    c = procurement
    if has_license:
        await seed_license(c)
    before = c["store"].snapshot(c["tenant"])
    calls = []
    expected = "reuse_license" if has_license else "request_quote"

    def handler(request):
        body = json.loads(request.content)
        assert body["response_format"] == {"type": "json_object"}
        context = json.loads(body["messages"][1]["content"])
        calls.append(1)
        observations = context["observations"]
        if not observations:
            output = {"intent": "procurement", "queries": [{"tool": "catalog", "query": "ci-seat"}]}
        elif len(observations) == 1:
            output = {"intent": "procurement", "queries": [{"tool": "licenses", "ref": "e1.0"}]}
        else:
            assert len(observations[1]["items"]) == int(has_license)
            output = {
                "intent": "procurement",
                "candidate": {"action": expected, "evidence": ["e2.0" if has_license else "e2"]},
            }
        truncated_final = invalid and len(observations) == 2
        text = '{"intent":' if truncated_final else json.dumps(output)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "length" if truncated_final else "stop",
                        "message": {
                            "content": text,
                            "reasoning_content": "private-reasoning-canary",
                        },
                    }
                ],
                "usage": {"prompt_tokens": 120, "completion_tokens": 40},
            },
        )

    # Synthetic 1 USD/Mtoken fixture needs space for three conservative reservations.
    # This affects only the HTTP double, not any approved real-model budget.
    model = paid_model(c, handler, assistant_round_usd=0.06)
    install(c, model)
    try:
        sid = await new(c, "procurement")
        body = await input_turn(c, sid)
        result = await run(c, sid, body)
        async with c["service"].connection() as conn:
            count = (
                await (
                    await conn.execute(
                        "SELECT count(*) AS n FROM approval_requests WHERE tenant=%s",
                        (c["tenant"],),
                    )
                ).fetchone()
            )["n"]
        record = artifact(
            "reuse" if has_license else "empty",
            result,
            before,
            c["store"].snapshot(c["tenant"]),
            count,
        )
        record["sample_origin"] = "synthetic_http_model_double_not_historical_response"
        target = Path(os.environ.get("CASEFLOW_D3_DIAGNOSTIC_EVIDENCE", str(tmp_path))) / (
            "invalid" if invalid else "valid"
        )
        save_artifact(record, target)
        assert count == 0 and record["business_snapshot_unchanged"]
        assert result["usage"]["known"] and result["usage"]["model_calls"] == 3
        assert result["usage"]["tool_calls"] == 2
        assert len(result["result"]["model_responses"]) == 3
        if invalid:
            assert result["mode"] == "structured" and result["status"] == "waiting"
            assert result["result"]["decision"] is None
            diagnostic = result["result"]["diagnostic"]
            assert diagnostic["classification"] == "model_json_invalid"
            assert diagnostic["finish_reason"] == "length"
            assert diagnostic["parse_position"] == {"offset": 10, "line": 1, "column": 11}
        else:
            assert result["mode"] == "model" and result["status"] == "completed"
            candidate = result["result"]["decision"]["candidate"]
            assert candidate["action"] == expected and candidate["executable"] is False
            assert candidate["requires_explicit_proposal_confirmation"] is True
        started = perf_counter()
        replay = await run(c, sid, body)
        print(
            json.dumps(
                {
                    "sample_origin": "synthetic_http_model_double",
                    "case": record["case"],
                    "invalid": invalid,
                    "replay_seconds": round(perf_counter() - started, 3),
                    "replay_reason": (replay.get("result") or {}).get("reason"),
                    "http_model_calls": len(calls),
                }
            ),
            flush=True,
        )
        assert replay == result and len(calls) == 3
        assert "private-reasoning-canary" not in json.dumps(result)
    finally:
        await model.client.aclose()


async def test_provider_envelope_failure_persists_and_same_key_does_not_repeat(closed):
    c = closed
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(200, content=b"synthetic-provider-private-canary")

    model = paid_model(c, handler)
    install(c, model)
    before = c["store"].snapshot(c["tenant"])
    try:
        sid = await new(c)
        body = await input_turn(c, sid)
        result = await run(c, sid, body)
        assert result["mode"] == "structured" and result["status"] == "waiting"
        diagnostic = result["result"]["diagnostic"]
        assert diagnostic["classification"] == "provider_json_invalid"
        assert diagnostic["parse_position"] == {"offset": 0, "line": 1, "column": 1}
        assert result["usage"]["model_calls"] == 1 and not result["usage"]["known"]
        assert result["result"]["model_responses"][0]["protocol"] == "rejected"
        assert await run(c, sid, body) == result and len(calls) == 1
        assert "canary" not in json.dumps(result)
        assert c["store"].snapshot(c["tenant"]) == before
    finally:
        await model.client.aclose()
