"""C5 options and business suggestions with real authorization and ScriptedModel."""

import pytest

from tests.test_d2_assistant_integration import BASE, ok
from tests.test_d3_assistant_integration import ScriptedModel, input_turn, install, new, run
from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p7_procurement_integration import procurement

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration


async def test_procurement_options_include_current_self_id(procurement):
    sid = await new(procurement, "procurement")
    value = ok(
        await procurement["client"].get(BASE + f"/{sid}/procurement-options", headers=auth("emp"))
    )
    assert value["self_id"] == "emp"
    assert value["people"] and value["catalog"]


@pytest.mark.parametrize("allowed", [True, False])
async def test_changed_business_ask_respects_current_capabilities(closed, monkeypatch, allowed):
    from core.assistant.service import Conversations

    c = closed
    sid = await new(c, "procurement")
    original = Conversations.capabilities

    async def capabilities(self, subject):
        value = await original(self, subject)
        value["offboarding"]["can_start"] = allowed
        return value

    monkeypatch.setattr(Conversations, "capabilities", capabilities)
    model = ScriptedModel([])
    install(c, model)
    value = await run(c, sid, await input_turn(c, sid, content="为我办理离职"))
    assert value["result"]["reason"] == "assistant_business_change_requires_new_conversation"
    explanation = value["result"]["explanation"]
    assert explanation["kind"] == "business_changed"
    if allowed:
        assert explanation["ask"]["type"] == "business"
        assert explanation["ask"]["options"][0]["value"] == "offboarding"
    else:
        assert "ask" not in explanation
    assert model.contexts == []
