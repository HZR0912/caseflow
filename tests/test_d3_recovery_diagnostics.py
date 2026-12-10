"""Synthetic recovery faults, no DB/network/model; not a replay of historical failures."""

import asyncio
import copy
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from core.assistant.evidence import SCHEMA_VERSION
from core.assistant.queries import ReadTools
from core.assistant.recovery_diagnostics import observation_summary, recovery_diagnostic
from core.assistant.runs import Runs
from core.errors import ApprovalError
from fastapi import HTTPException


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (TimeoutError("private-canary"), "timeout"),
        (httpx.ReadTimeout("private-canary"), "timeout"),
        (ApprovalError(409, "assistant_evidence_expired"), "evidence_expired"),
        (ApprovalError(409, "assistant_evidence_changed"), "evidence_changed"),
        (ApprovalError(409, "assistant_catalog_changed"), "catalog_changed"),
        (
            ApprovalError(409, "assistant_version_conflict_reload_required"),
            "version_conflict_reload_required",
        ),
        (ApprovalError(403, "private-canary"), "source_unreadable"),
        (HTTPException(404, "private-canary"), "source_unreadable"),
        (httpx.ConnectError("private-canary"), "source_unavailable"),
        (ValueError("private-canary"), "invalid_evidence"),
        (ApprovalError(503, "private-canary"), "source_unavailable"),
        (ApprovalError(409, {"private-canary": "unknown"}), "unclassified_rejection"),
    ],
)
def test_rejection_classifications_do_not_serialize_exception(error, expected):
    result = recovery_diagnostic(error, {"stage": "read_source", "tool": "catalog"}, 0.125)
    assert result["classification"] == expected
    assert result["elapsed_ms"] == 125
    assert "canary" not in json.dumps(result)


def saved():
    return {
        "query": {"tool": "catalog", "query": "ci-seat"},
        "expires_at": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
        "version_digest": "synthetic-version",
    }


def test_malformed_evidence_summary_never_exposes_values_or_breaks_rejection():
    result = observation_summary(
        [
            None,
            {"query": "private-canary", "ref": "private-canary", "tool": "private-canary"},
            {
                "query": {"ref": "e1.0"},
                "ref": "e2",
                "tool": "licenses",
                "complete": True,
                "items": [{"data": "private-canary"}],
            },
        ]
    )
    assert "canary" not in json.dumps(result)
    assert result[-1] == {
        "ref": "e2",
        "tool": "licenses",
        "target_ref": "e1.0",
        "complete": True,
        "item_count": 1,
    }


@pytest.mark.parametrize("fault", ["expired", "changed", "denied", "unavailable", "invalid"])
async def test_read_boundary_reports_exact_stage_without_changing_rejection(fault):
    tools = ReadTools(SimpleNamespace(approvals=None), None, None, None, None)
    observation = saved()

    async def read(query, observations):
        if fault == "denied":
            raise ApprovalError(403, "private-canary")
        if fault == "unavailable":
            raise httpx.ConnectError("private-canary")
        return {"version_digest": "different"}

    tools.call = read
    if fault == "expired":
        observation["expires_at"] = "2000-01-01T00:00:00+00:00"
    if fault == "invalid":
        observation["query"] = {"tool": "private-canary"}
    progress = {}
    with pytest.raises((ApprovalError, httpx.ConnectError, ValueError)) as caught:
        await tools.reauthorize([observation], progress)
    result = recovery_diagnostic(caught.value, progress, 0)
    assert (
        result["classification"]
        == {
            "expired": "evidence_expired",
            "changed": "evidence_changed",
            "denied": "source_unreadable",
            "unavailable": "source_unavailable",
            "invalid": "invalid_evidence",
        }[fault]
    )
    assert (
        result["stage"]
        == {
            "expired": "validate_observation",
            "invalid": "validate_observation",
            "changed": "compare_source",
            "denied": "read_source",
            "unavailable": "read_source",
        }[fault]
    )
    assert result["completed_observations"] == 0
    assert "canary" not in json.dumps(result)


@asynccontextmanager
async def connection():
    yield SimpleNamespace(transaction=connection)


async def test_eight_second_timeout_hides_candidate_and_same_key_never_calls_model(caplog):
    payload = {
        "schema_version": SCHEMA_VERSION,
        "observations": [saved()],
        "decision": {"candidate": "private-canary"},
        "model_responses": [
            {
                "call": 3,
                "protocol": "validated",
                "candidate_action": "request_quote",
                "evidence": ["e1"],
            }
        ],
    }
    original = copy.deepcopy(payload)

    async def view(*args):
        return {"version": 1}

    conversations = SimpleNamespace(
        get=view,
        row=view,
        open=lambda *args: copy.deepcopy(payload),
        approvals=SimpleNamespace(connection=connection),
    )

    async def blocked(observations, progress):
        progress.update(stage="read_source", tool="catalog", observation_index=0)
        await asyncio.Event().wait()

    class NoModel:
        def __getattr__(self, name):
            pytest.fail("Recovery must never use a model")

    runs = Runs(conversations, NoModel(), SimpleNamespace(reauthorize=blocked), None)

    async def row(*args):
        return dict(
            status="completed",
            source_version=1,
            payload="encrypted",
            mode="model",
            provider="synthetic",
            model="synthetic",
            model_calls=3,
            tool_calls=2,
            input_tokens=120,
            output_tokens=40,
            usage_known=True,
            reserved_usd=0,
            reported_cost_usd=0,
        )

    runs.row = row
    result = await runs.get(None, "synthetic-session", "same-key")
    assert result["status"] == "waiting"
    assert result["result"]["reason"] == "assistant_evidence_changed_or_unavailable"
    assert result["result"]["decision"] is None and not result["result"]["observations"]
    diagnostic = result["result"]["recovery_diagnostic"]
    assert diagnostic["classification"] == "timeout"
    assert diagnostic["elapsed_ms"] >= 7900
    assert diagnostic["tool"] == "catalog" and diagnostic["observation_index"] == 0
    assert "canary" not in json.dumps(result) + caplog.text
    assert payload == original  # Projection never mutates stored evidence.
    from scripts.d3_smoke_evidence import artifact

    record = artifact("empty", result, {"orders": []}, {"orders": []}, 0)
    assert record["model_next_step"] == {"action": "request_quote", "evidence": ["e1"]}
    assert record["server_verdict"]["decision_accepted"] is False
    assert record["observations"][0]["item_count"] == 0
    assert record["recovery_diagnostic"]["classification"] == "timeout"
    assert record["usage"]["model_calls"] == 3
    assert record["business_snapshot_unchanged"] and record["approval_requests_in_tenant"] == 0
