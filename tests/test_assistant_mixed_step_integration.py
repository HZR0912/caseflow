"""C1: Mixed-step normalization — queries-only extraction when model adds conclusions."""

import pytest

from tests.test_d2_assistant_integration import BASE, new, ok
from tests.test_d3_assistant_integration import ScriptedModel, input_turn, install, run
from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p7_procurement_integration import procurement

__all__ = ["closed", "opa_server", "procurement"]


@pytest.mark.integration
async def test_mixed_step_queries_executed_and_conclusions_dropped(procurement):
    c = procurement
    sid = await new(c, "procurement")
    # The quote suggestion needs both the product and a complete empty license observation.
    script = [
        {
            "intent": "procurement",
            "queries": [{"tool": "catalog", "query": "ci-seat"}],
            "questions": ["quantity"],
        },
        {
            "intent": "procurement",
            "queries": [{"tool": "licenses", "ref": "e1.0"}],
        },
        {
            "intent": "procurement",
            "candidate": {
                "action": "request_quote",
                "evidence": ["e1.0", "e2"],
            },
            "procurement_goal": {
                "quantity_text": "一席",
                "purpose_text": "研发构建",
                "items": ["e1.0"],
                "people": [],
            },
        },
    ]
    install(c, ScriptedModel(script))
    result = await run(c, sid, await input_turn(c, sid, content="需要一席持续集成工具用于研发构建"))
    payload = result["result"]
    assert result["status"] == "completed", payload["reason"]
    assert payload["reason"] is None
    assert result["mode"] == "test_model"
    assert result["usage"]["model_calls"] == 3
    assert result["usage"]["tool_calls"] == 2

    responses = payload["model_responses"]
    assert [r["protocol"] for r in responses] == [
        "validated_queries_only",
        "validated",
        "validated",
    ]
    assert responses[0]["dropped"] == ["questions"]
    assert "questions" not in responses[0]
    assert responses[0]["queries"] == [{"tool": "catalog", "ref": None}]

    catalog, licenses = payload["observations"]
    assert catalog["tool"] == "catalog"
    assert [(item["ref"], item["data"]["item_id"]) for item in catalog["items"]] == [
        ("e1.0", "ci-seat")
    ]
    assert licenses["tool"] == "licenses" and licenses["query"]["ref"] == "e1.0"
    assert licenses["ref"] == "e2" and licenses["complete"] and licenses["items"] == []
    decision = payload["decision"]
    assert not decision["questions"]
    assert decision["candidate"]["action"] == "request_quote"
    assert decision["candidate"]["evidence"] == ["e1.0", "e2"]
    assert decision["candidate"]["executable"] is False
    assert decision["procurement_draft"]["item_ids"] == ["ci-seat"]
    assert decision["procurement_draft"]["quantity"] == 1
    assert decision["procurement_draft"]["purpose"] == "研发构建"

    events = ok(await c["client"].get(BASE + f"/{sid}/events", headers=auth("emp")))["items"]
    assert [
        (e["data"]["tool"], e["data"]["reference"]) for e in events if e["kind"] == "query_observed"
    ] == [
        ("catalog", catalog["ref"]),
        ("licenses", licenses["ref"]),
    ]


@pytest.mark.integration
async def test_mixed_step_with_blacklisted_tool_still_rejected(procurement):
    c = procurement
    sid = await new(c, "procurement")
    script = [
        {
            "intent": "procurement",
            "queries": [{"tool": "not_in_whitelist"}],
            "questions": ["quantity"],
        }
    ]
    install(c, ScriptedModel(script))
    result = await run(c, sid, await input_turn(c, sid))
    assert result["status"] == "waiting"
    assert result["result"]["reason"] == "model_protocol_invalid"
    assert result["result"]["observations"] == []
