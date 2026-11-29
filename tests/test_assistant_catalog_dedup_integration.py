"""C4 must not repeat an already observed empty-keyword catalog read."""

import pytest
from core.assistant.queries import ReadTools

from tests.test_d2_assistant_integration import BASE, ok
from tests.test_d3_assistant_integration import ScriptedModel, input_turn, install, new, run
from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p7_procurement_integration import procurement

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration


@pytest.mark.parametrize("stocked", [True, False], ids=["stocked", "empty"])
async def test_existing_empty_keyword_catalog_observation_is_reused(
    procurement, monkeypatch, stocked
):
    if not stocked:
        original_supplier = ReadTools.supplier

        async def empty_catalog(self, operation, *args, **kwargs):
            if operation == "catalog":
                return []
            return await original_supplier(self, operation, *args, **kwargs)

        monkeypatch.setattr(ReadTools, "supplier", empty_catalog)

    catalog_queries = [
        {"tool": "catalog", "query": "不存在的电脑"},
        {"tool": "catalog", "query": ""},
    ]
    model = ScriptedModel(
        [
            {"intent": "procurement", "queries": catalog_queries},
            {"intent": "procurement", "questions": ["select_item"]},
        ]
    )
    install(procurement, model)
    sid = await new(procurement, "procurement")
    value = await run(procurement, sid, await input_turn(procurement, sid, content="想采购电脑"))

    assert value["status"] == "completed", value
    result = value["result"]
    assert result["reason"] is None
    assert result["explanation"]["kind"] == "catalog_empty"
    assert [o["query"] for o in model.contexts[-1]["observations"]] == catalog_queries
    assert value["usage"]["tool_calls"] == 2
    observations = result["observations"]
    assert [o["query"] for o in observations] == catalog_queries
    assert observations[0]["items"] == []
    assert bool(observations[1]["items"]) is stocked
    ask = result["explanation"]["ask"]
    assert ask["type"] == "item"
    assert bool(ask["options"]) is stocked
    if stocked:
        name = observations[1]["items"][0]["data"]["name"]
        assert name in "".join(result["explanation"]["facts"])
    else:
        assert result["explanation"]["facts"] == []

    events = ok(await procurement["client"].get(BASE + f"/{sid}/events", headers=auth("emp")))
    assert [event["kind"] for event in events["items"] if event["kind"].startswith("query_")] == [
        "query_requested",
        "query_observed",
        "query_requested",
        "query_observed",
    ]
