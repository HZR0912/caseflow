"""Phase-two online evaluation bridge; public network is strictly opt-in."""

import os
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from scripts import procurement_phase2_rag as rag


def test_default_never_reads_secrets_or_starts_child(monkeypatch):
    monkeypatch.delenv(rag.OPT_IN, raising=False)
    secret = Mock(side_effect=AssertionError("dotenv read without opt-in"))
    spawn = Mock(side_effect=AssertionError("child started without opt-in"))
    monkeypatch.setattr(rag, "secret_values", secret)
    monkeypatch.setattr(rag.subprocess, "run", spawn)
    assert rag.run_if_enabled("not a DSN") is None
    assert rag.main(["--probe"]) == 0
    assert rag.main(["--child", "85", "unused"]) == 1
    secret.assert_not_called()
    spawn.assert_not_called()


@pytest.mark.parametrize(
    "value",
    [
        "http://dashscope.aliyuncs.com/compatible-mode/v1",
        "https://dashscope.aliyuncs.com.evil.example/compatible-mode/v1",
        "https://user@dashscope.aliyuncs.com/compatible-mode/v1",
        "https://dashscope.aliyuncs.com:444/compatible-mode/v1",
        "https://dashscope.aliyuncs.com/compatible-mode/v1?",
        "https://dashscope.aliyuncs.com/compatible-mode/v1#",
        "https://dashscope.aliyuncs.com/other",
        "https://[invalid/compatible-mode/v1",
    ],
)
def test_untrusted_endpoint_not_sent_credentials(value):
    with pytest.raises(rag.Rejected, match="invalid-dashscope-endpoint"):
        rag.validated_base(value)
    assert rag.validated_base(rag.DEFAULT_BASE + "/") == rag.DEFAULT_BASE


def hybrid():
    return dict(
        mode="online-hybrid",
        embedder=rag.NAME,
        top_k=5,
        n=48,
        rows=[dict(id=i, online_vector_state="hybrid") for i in range(48)],
        online_vector_states={"hybrid": 48},
        failed_routes={},
        offset_returned=1,
        offset_accuracy=1.0,
    )


def test_report_requires_every_case_hybrid_and_no_failed_routes():
    report = hybrid()
    result = {"reports": [dict(mode="offline-text"), report]}
    assert rag.validate_report(result) is report
    report["rows"][0]["online_vector_state"] = "partial"
    with pytest.raises(rag.Rejected, match="rag-hybrid-incomplete"):
        rag.validate_report(result)
    report["rows"][0]["online_vector_state"] = "hybrid"
    report["failed_routes"] = {"vector_rewrite_1": 1}
    with pytest.raises(rag.Rejected, match="rag-failed-routes"):
        rag.validate_report(result)
    report["mode"] = "online-hybrid-degraded"
    with pytest.raises(rag.Rejected, match="rag-hybrid-required"):
        rag.validate_report(result)


def test_meter_preserves_dashscope_batch_contract_and_rejects_oversize():
    inner = SimpleNamespace(name=rag.NAME, embed=Mock(return_value=[[1.0] * 1024] * 10))
    meter = rag.MeteredEmbedder(inner, 85)
    assert isinstance(meter, rag.embedder.DashScopeEmbedder)
    assert meter.max_batch_size == 10
    with pytest.raises(rag.Rejected, match="embedding-invalid-batch-size"):
        meter.embed(["fixture"] * 11)
    assert meter.calls == 0
    inner.embed.assert_not_called()
    assert len(meter.embed(["fixture"] * 10)) == 10
    assert meter.calls == inner.embed.call_count == 1


def test_request_cap_stops_before_next_send():
    inner = SimpleNamespace(name=rag.NAME, embed=Mock(return_value=[[1.0] * 1024]))
    meter = rag.MeteredEmbedder(inner, 1)
    assert meter.embed(["fixture"])
    for _ in range(2):
        with pytest.raises(rag.Rejected, match="embedding-request-cap"):
            meter.embed(["fixture"])
    assert meter.calls == inner.embed.call_count == 1


@pytest.mark.parametrize("status", [401, 403, 429, 503])
def test_failure_breaker_blocks_future_requests(status):
    response = httpx.Response(status, request=httpx.Request("POST", "https://example.invalid"))
    inner = SimpleNamespace(
        name=rag.NAME, embed=Mock(side_effect=lambda _: response.raise_for_status())
    )
    meter = rag.MeteredEmbedder(inner, 85)
    for _ in range(4):
        with pytest.raises(rag.Rejected, match="embedding-"):
            meter.embed(["fixture"])
    assert meter.calls == inner.embed.call_count == (2 if status == 503 else 1)
    assert meter.last_http_status == status


@pytest.mark.integration
def test_paid_rag_verifier_entrypoint():
    if os.getenv(rag.OPT_IN) != "1":
        pytest.skip(f"online retrieval requires {rag.OPT_IN}=1")
    try:
        limit = int(os.getenv("CASEFLOW_PHASE2_RAG_REQUEST_CAP", str(rag.MAX_REQUESTS)))
        result = rag.run_if_enabled(os.getenv("DATABASE_URL", ""), limit=limit)
    except Exception as exc:
        # No original traceback or locals: these may include the isolated DSN or credentials.
        code = str(exc) if isinstance(exc, rag.Rejected) else type(exc).__name__
        pytest.fail(code, pytrace=False)
    assert result["status"] == "passed"
