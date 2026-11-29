"""Real recovery/ACL/storage, explicit supplier fault doubles and scripted model; no paid calls."""

import asyncio
import json
from time import perf_counter

import pytest
from core.assistant.queries import ReadTools
from core.errors import ApprovalError

from tests.test_d3_assistant_integration import ScriptedModel, input_turn, install, new, run
from tests.test_p0_p1_http_closure import closed, opa_server
from tests.test_p7_procurement_integration import procurement

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration


@pytest.mark.parametrize("fault", ["slow", "changed", "denied"])
async def test_same_key_recovery_fault_is_distinguished_and_recoverable(
    procurement, monkeypatch, fault
):
    c = procurement
    model = ScriptedModel(
        [
            {"intent": "procurement", "queries": [{"tool": "catalog", "query": "ci-seat"}]},
            {"intent": "procurement", "questions": ["quantity"]},
        ]
    )
    install(c, model)
    sid = await new(c, "procurement")
    body = await input_turn(c, sid)
    before = c["store"].snapshot(c["tenant"])
    initial = await run(c, sid, body)
    assert initial["status"] == "completed" and len(model.contexts) == 2
    original = ReadTools.supplier

    async def supplier(self, action, *args):
        if fault == "slow":
            await asyncio.Event().wait()
        if fault == "denied":
            raise ApprovalError(403, "synthetic-source-unreadable")
        items = await original(self, action, *args)
        # Explicit changed observation double; never changes catalog/price in the database.
        return [item.model_copy(update={"name": item.name + " synthetic change"}) for item in items]

    with monkeypatch.context() as patch:
        patch.setattr(ReadTools, "supplier", supplier)
        started = perf_counter()
        rejected = await run(c, sid, body)
        elapsed = perf_counter() - started
    diagnostic = rejected["result"]["recovery_diagnostic"]
    print(
        json.dumps(
            {
                "sample_origin": "explicit_recovery_fault_double",
                "fault": fault,
                "diagnostic": diagnostic,
                "request_seconds": round(elapsed, 3),
            }
        ),
        flush=True,
    )
    assert rejected["status"] == "waiting"
    assert rejected["result"]["reason"] == "assistant_evidence_changed_or_unavailable"
    assert rejected["result"]["decision"] is None and not rejected["result"]["observations"]
    assert (
        diagnostic["classification"]
        == {
            "slow": "timeout",
            "changed": "evidence_changed",
            "denied": "source_unreadable",
        }[fault]
    )
    assert diagnostic["tool"] == "catalog" and diagnostic["observation_index"] == 0
    assert diagnostic["stage"] == ("compare_source" if fault == "changed" else "read_source")
    assert rejected["usage"] == initial["usage"] and len(model.contexts) == 2
    # A transient read failure does not overwrite the saved result or allocate another run.
    assert await run(c, sid, body) == initial and len(model.contexts) == 2
    assert c["store"].snapshot(c["tenant"]) == before
    async with c["service"].connection() as conn:
        row = await (
            await conn.execute(
                "SELECT count(*) AS n FROM approval_requests WHERE tenant=%s", (c["tenant"],)
            )
        ).fetchone()
        assert row["n"] == 0
