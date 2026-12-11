"""C4 persisted templates using ScriptedModel and real authorized tools."""

import json

import pytest

from tests.test_d2_assistant_integration import BASE, ok
from tests.test_d3_assistant_integration import ScriptedModel, input_turn, install, new, run
from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p7_procurement_integration import procurement

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration


def complete_script():
    return [
        {
            "intent": "procurement",
            "queries": [
                {"tool": "catalog", "query": "ci-seat"},
                {"tool": "people", "query": "emp"},
            ],
        },
        {"intent": "procurement", "queries": [{"tool": "licenses", "ref": "e1.0"}]},
        {
            "intent": "procurement",
            "candidate": {
                "action": "request_quote",
                "evidence": ["e1.0", "e2.0", "e3"],
                "lines": [{"item": "e1.0", "quantity": 1, "people": ["e2.0"], "licenses": []}],
            },
            "procurement_goal": {
                "items": ["e1.0"],
                "people": ["e2.0"],
                "quantity_text": "1 席",
                "purpose_text": "研发",
            },
            "facts": [{"field": "purpose", "source": "user", "source_field": "purpose"}],
        },
    ]


async def test_complete_explanation_and_persistent_safe_summaries(procurement, monkeypatch):
    from core.assistant.queries import ReadTools

    c = procurement
    sid = await new(c, "procurement")
    model = ScriptedModel(complete_script())
    install(c, model)
    body = await input_turn(
        c, sid, content="为 emp 采购 1 席 ci-seat，用于研发", facts={"purpose": "研发"}
    )
    value = await run(c, sid, body)
    assert value["result"]["reason"] is None, value["result"]["reason"]
    assert value["status"] == "completed", value
    explanation = value["result"]["explanation"]
    assert explanation["kind"] == "complete"
    await input_turn(c, sid, version=1, content="再补一句")

    async def forbidden(*args, **kwargs):
        raise AssertionError("GET summaries must not reauthorize observations")

    monkeypatch.setattr(ReadTools, "reauthorize", forbidden)
    restored = ok(await c["client"].get(BASE + f"/{sid}", headers=auth("emp")))
    assert restored["summaries"] == [
        {
            "turn_key": body["turn_key"],
            "kind": explanation["kind"],
            "summary": explanation["summary"],
        }
    ]
    assert all(
        text not in json.dumps(restored["summaries"], ensure_ascii=False)
        for text in ["研发", "ci-seat", "emp", "55.00"]
    )
    assert len(model.contexts) == 3


@pytest.mark.parametrize("used", [1, 6])
async def test_empty_keyword_search_adds_one_catalog_read_if_budget_remains(procurement, used):
    c = procurement
    sid = await new(c, "procurement")
    model = ScriptedModel(
        [
            {
                "intent": "procurement",
                "queries": [{"tool": "catalog", "query": f"不存在的电脑{i}"} for i in range(used)],
            },
            {"intent": "procurement", "questions": ["select_item"]},
        ]
    )
    install(c, model)
    value = await run(c, sid, await input_turn(c, sid, content="想采购电脑"))
    assert value["status"] == "completed", value
    explanation = value["result"]["explanation"]
    assert explanation["kind"] == "catalog_empty"
    observations = value["result"]["observations"]
    assert value["usage"]["tool_calls"] == used + (used < 6)
    assert len(model.contexts) == 2
    if used < 6:
        assert observations[-1]["query"] == {"tool": "catalog", "query": ""}
        name = observations[-1]["items"][0]["data"]["name"]
        assert name in "".join(explanation["facts"])
        events = ok(await c["client"].get(BASE + f"/{sid}/events", headers=auth("emp")))
        assert sum(e["kind"] == "query_requested" for e in events["items"]) == 2
    else:
        assert len(observations) == used and explanation["facts"] == []


async def test_explanation_failure_does_not_change_result(closed, monkeypatch, caplog):
    import core.assistant.runs as runs

    def broken(*args, **kwargs):
        raise RuntimeError("synthetic template error")

    monkeypatch.setattr(runs, "describe", broken, raising=False)
    model = ScriptedModel([{"intent": "offboarding", "questions": ["effective_date"]}])
    install(closed, model)
    sid = await new(closed)
    value = await run(closed, sid, await input_turn(closed, sid))
    assert value["status"] == "completed"
    assert value["result"]["reason"] is None
    assert value["result"]["decision"]["questions"] == ["请明确生效日期。"]
    assert value["result"]["explanation"] is None
    assert "explanation_failed" in caplog.text


async def test_failed_supplement_is_counted_but_no_products_are_claimed(procurement, monkeypatch):
    from core.assistant.queries import ReadTools

    original = ReadTools.call

    async def fail_empty(self, query, observations):
        if query.tool == "catalog" and query.query == "":
            raise TimeoutError("synthetic catalog timeout")
        return await original(self, query, observations)

    monkeypatch.setattr(ReadTools, "call", fail_empty)
    model = ScriptedModel(
        [
            {"intent": "procurement", "queries": [{"tool": "catalog", "query": "电脑"}]},
            {"intent": "procurement", "questions": ["select_item"]},
        ]
    )
    install(procurement, model)
    sid = await new(procurement, "procurement")
    value = await run(procurement, sid, await input_turn(procurement, sid, content="采购电脑"))
    assert value["status"] == "completed" and value["result"]["reason"] is None
    assert value["usage"]["tool_calls"] == 2
    assert len(value["result"]["observations"]) == 1
    assert value["result"]["explanation"]["facts"] == []


async def test_last_validated_decision_survives_later_invalid_json(procurement, monkeypatch):
    import core.assistant.runs as runs

    seen = []

    def capture(*args):
        seen.append(args[4])
        return {
            "kind": "invalid",
            "summary": "本轮未得到可用建议。",
            "headline": "请重新说明。",
            "facts": [],
            "next": "",
        }

    monkeypatch.setattr(runs, "describe", capture, raising=False)
    model = ScriptedModel(
        [
            {"intent": "procurement", "queries": [{"tool": "catalog", "query": "ci-seat"}]},
            "not json",
        ]
    )
    install(procurement, model)
    sid = await new(procurement, "procurement")
    value = await run(procurement, sid, await input_turn(procurement, sid))
    assert value["result"]["reason"] == "model_protocol_invalid"
    assert seen and seen[0].queries[0].tool == "catalog"
