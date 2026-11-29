"""Explicit uncharged model doubles; rejected outputs must create no business effects."""

import pytest

from tests.test_d2_assistant_integration import new
from tests.test_d3_assistant_integration import ScriptedModel, input_turn, install, run
from tests.test_p0_p1_http_closure import closed, opa_server
from tests.test_p7_procurement_integration import procurement

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration


@pytest.mark.parametrize(
    "reply,reason",
    [
        pytest.param(
            {"questions": ["missing_evidence"]}, "model_protocol_invalid", id="missing-intent"
        ),
        pytest.param(
            {"intent": "refund", "questions": ["missing_evidence"]},
            "model_protocol_invalid",
            id="unsupported-business",
        ),
        pytest.param(
            {"intent": "procurement", "candidate": {"action": "prepare_procurement"}},
            "model_protocol_invalid",
            id="missing-candidate-evidence",
        ),
        pytest.param(
            {
                "intent": "procurement",
                "candidate": {"action": "prepare_procurement", "evidence": ["e99.0"]},
            },
            "assistant_citation_unproven",
            id="hallucinated-source",
        ),
        pytest.param(
            {
                "intent": "procurement",
                "queries": [{"tool": "assets", "ref": "e99.0"}],
            },
            "assistant_reference_unproven_or_expired",
            id="hallucinated-person-resource-handle",
        ),
        pytest.param(
            {
                "intent": "procurement",
                "questions": ["missing_evidence"],
                "facts": [
                    {
                        "field": "quoted_total_cents",
                        "source": "user",
                        "source_field": "quoted_total_cents",
                        "value": 1,
                    }
                ],
            },
            "model_protocol_invalid",
            id="model-authored-price",
        ),
    ],
)
async def test_rejected_protocol_has_zero_business_effects(procurement, reply, reason):
    c = procurement
    model = ScriptedModel([reply])
    install(c, model)
    before = c["store"].snapshot(c["tenant"])
    sid = await new(c, "procurement")
    result = await run(c, sid, await input_turn(c, sid))
    # Invalid JSON/schema takes the existing explicit rule fallback; a valid
    # envelope rejected for provenance retains the declared test model mode.
    expected_mode = "structured" if reason == "model_protocol_invalid" else "test_model"
    assert result["mode"] == expected_mode and result["status"] == "waiting"
    assert result["result"]["reason"] == reason, result
    assert not result["result"]["decision"]
    assert len(model.contexts) == 1
    assert c["store"].snapshot(c["tenant"]) == before
    async with c["service"].connection() as conn:
        row = await (
            await conn.execute(
                "SELECT count(*) AS n FROM approval_requests WHERE tenant=%s", (c["tenant"],)
            )
        ).fetchone()
        assert row["n"] == 0
