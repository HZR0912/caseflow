"""No-charge smoke harness tests; real provider is explicitly opt-in only."""

import asyncio
import json
import os
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
from core.graph.readonly_tools import READONLY_TOOL_NAMES, ReadonlyToolBundle, ReadonlyToolContext
from psycopg.pq import TransactionStatus
from scripts import procurement_v2_stage4_live_smoke as smoke


def test_cli_requires_explicit_live_opt_in(monkeypatch):
    def no_execute(*args):
        pytest.fail("no model or infrastructure without --live")

    monkeypatch.setattr(smoke, "execute", no_execute)
    with pytest.raises(SystemExit, match="0"):
        smoke.main(["--help"])
    with pytest.raises(SystemExit, match="2"):
        smoke.main([])
    assert smoke.OUTPUT.name == "procurement-v2-stage4-smoke.json"


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://127.0.0.1:5432/caseflow_verify_test",
        "postgresql://127.0.0.1:15432/caseflow",
        "postgresql://db.example.com:15432/caseflow_verify_test",
        "postgresql://127.0.0.1:15432/caseflow_verify_test?options=bad",
    ],
)
def test_disposable_database_required(url):
    with pytest.raises(smoke.SmokeFailure, match="isolated-database-required"):
        smoke.isolated_url(url)
    assert smoke.isolated_url("postgresql://127.0.0.1:15432/caseflow_verify_test")


def test_only_read_tools_in_graph_and_model_envelope():
    bundle = ReadonlyToolBundle(ReadonlyToolContext(request=None, subject=None, approvals=None))
    assert (
        set(smoke.readonly_names((tool.name for tool in bundle.tools), exact=True))
        == READONLY_TOOL_NAMES
    )
    assert (
        set(
            smoke.readonly_names((s["function"]["name"] for s in bundle.tool_schemas()), exact=True)
        )
        == READONLY_TOOL_NAMES
    )
    for invalid in (["submit_procurement"], ["read_catalog", "read_catalog"], []):
        with pytest.raises(smoke.SmokeFailure, match="non-readonly-tool-surface"):
            smoke.readonly_names(invalid, exact=True)


def test_exact_unicode_offsets_and_canonical_version():
    chunks, docs = smoke.corpus()
    chunk = next(c for c in chunks.values() if c.doc_key == "procurement-seat")
    ref = dict(
        chunk_id=chunk.chunk_id,
        char_start=chunk.char_start,
        char_end=chunk.char_end,
        version=chunk.version,
        quote=chunk.text,
        citation=chunk.title,
    )
    assert (
        docs[chunk.doc_key + "@" + chunk.version].body[ref["char_start"] : ref["char_end"]]
        == ref["quote"]
    )
    assert smoke.verify_quotes([ref]) == 1
    for delta in (
        {"char_start": ref["char_start"] + 1},
        {"quote": "不是原文"},
        {"version": "fake"},
    ):
        with pytest.raises(smoke.SmokeFailure, match="invalid-policy-quote-offset"):
            smoke.verify_quotes([{**ref, **delta}])
    with pytest.raises(smoke.SmokeFailure, match="policy-quotes-missing"):
        smoke.verify_quotes([])


async def test_boundary_checks_task_context_and_actual_pg_result(monkeypatch):
    probe = smoke.Probe()
    probe.sid.set("opaque-id")
    approval = SimpleNamespace(url="not-used")
    calls = []
    lock_free = True

    class IndependentConnection:
        @asynccontextmanager
        async def transaction(self):
            yield

        async def execute(self, sql, args):
            calls.append((sql, args))
            return self

        async def fetchone(self):
            return (lock_free,)

    @asynccontextmanager
    async def managed_conn():
        yield IndependentConnection()

    async def connect(*args, **kwargs):
        return managed_conn()

    monkeypatch.setattr(smoke.psycopg.AsyncConnection, "connect", connect)
    active = SimpleNamespace(info=SimpleNamespace(transaction_status=TransactionStatus.INTRANS))
    with (
        probe.track(probe.connections, active),
        pytest.raises(smoke.SmokeFailure, match="under-session-or-transaction"),
    ):
        await probe.boundary(approval, "tool", "read_catalog")
    with (
        probe.track(probe.sessions, "assistant:opaque-id"),
        pytest.raises(smoke.SmokeFailure, match="under-session-or-transaction"),
    ):
        await probe.boundary(approval, "model", "tools")
    assert not calls
    await probe.boundary(approval, "tool", "search_policy")
    assert "pg_try_advisory_xact_lock" in calls[0][0] and type(calls[0][1][0]) is int
    assert probe.events[-1] == dict(
        kind="tool", name="search_policy", session=False, transaction=False, lock_free=True
    )
    lock_free = False
    with pytest.raises(smoke.SmokeFailure, match="advisory-lock-held"):
        await probe.boundary(approval, "model", "emit")


async def test_live_client_fail_closed_and_reserves_wire_calls(monkeypatch, tmp_path):
    probe = smoke.Probe()

    async def observe(_, kind, phase):
        probe.events.append({"kind": kind, "phase": phase})

    monkeypatch.setattr(probe, "boundary", observe)
    calls = []
    statuses = iter([429, 200, 503, 429])

    async def send(_, request, **kwargs):
        calls.append(request)
        return httpx.Response(next(statuses), request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    provider = SimpleNamespace(
        base_url="https://example.com/v1", input_usd_per_million=1, output_usd_per_million=2
    )
    meter = smoke.Meter(tmp_path / "budget.json")
    async with smoke.LiveClient(provider, probe, None, meter) as client:
        url = provider.base_url + "/chat/completions"
        with pytest.raises(smoke.SmokeFailure, match="non-readonly-tool-surface"):
            await client.post(
                url, json={"model": smoke.MODEL, "tools": [{"function": {"name": "submit"}}]}
            )
        for status in [429, 200, 503, 429]:
            response = await client.post(url, json={"model": smoke.MODEL})
            assert response.status_code == status
        assert meter.open and meter.calls == 4 and meter.infra_errors == 3
        with pytest.raises(smoke.SmokeFailure, match="infra-circuit-open"):
            await client.post(url, json={"model": smoke.MODEL})
    assert len(calls) == 4
    assert smoke.DEFAULT_PATH.name == "budget.json"


async def test_wire_cancellation_trips_breaker_at_two(monkeypatch, tmp_path):
    probe = smoke.Probe()

    async def observe(_, kind, phase):
        probe.events.append({"kind": kind, "phase": phase})

    async def cancel(*args, **kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr(probe, "boundary", observe)
    monkeypatch.setattr(httpx.AsyncClient, "send", cancel)
    provider = SimpleNamespace(
        base_url="https://example.com/v1", input_usd_per_million=0, output_usd_per_million=0
    )
    ledger = tmp_path / "budget.json"
    meter = smoke.Meter(ledger)
    async with smoke.LiveClient(provider, probe, None, meter) as client:
        url = provider.base_url + "/chat/completions"
        for _ in range(2):
            with pytest.raises(asyncio.CancelledError):
                await client.post(url, json={"model": smoke.MODEL})
        with pytest.raises(smoke.SmokeFailure, match="infra-circuit-open"):
            await client.post(url, json={"model": smoke.MODEL})
    assert meter.open and meter.calls == meter.infra_errors == 2
    assert '"reserved_usd":"0.016"' in ledger.read_text()


def test_checked_keeps_only_allowlisted_details():
    known = httpx.Response(409, json={"detail": smoke.CONDITION_NOT_MET})
    unknown = httpx.Response(409, json={"detail": "secret-fixture"})
    with pytest.raises(smoke.SmokeFailure, match=f"^submit-http-409-{smoke.CONDITION_NOT_MET}$"):
        smoke.checked(known, "submit")
    with pytest.raises(smoke.SmokeFailure, match=r"^submit-http-409$"):
        smoke.checked(unknown, "submit")


@pytest.mark.integration
def test_unpaid_drift_verifier_entrypoint(tmp_path):
    if os.getenv("CASEFLOW_STAGE4_UNPAID_DRIFT") != "1":
        pytest.skip("isolated unpaid drift rehearsal requires CASEFLOW_STAGE4_UNPAID_DRIFT=1")
    if os.getenv("CASEFLOW_STAGE4_PAID_SMOKE") == "1":
        pytest.fail("paid smoke must be disabled for the rehearsal")
    from tests.test_investigation_subgraph import ADD, call, completion

    def replay(request):
        envelope = json.loads(request.content)
        if "tools" not in envelope:
            return completion(
                proposal=dict(
                    schema_version=2,
                    ops=[
                        dict(ADD, recipients=["emp"], reuse_mode="preferred"),
                        dict(op="set_draft_meta", purpose="研发"),
                    ],
                )
            )
        if any(msg["role"] == "tool" for msg in envelope["messages"]):
            return completion()
        return completion(
            calls=[
                call(name, json.dumps(args, ensure_ascii=False), f"fixture_{i}")
                for i, (name, args) in enumerate(
                    (
                        ("read_catalog", {"query": "ci-seat"}),
                        ("read_reusable_licenses", {"item_id": "ci-seat"}),
                        ("read_budget_threshold", {}),
                        ("read_authorized_people", {"query": "emp"}),
                        ("search_policy", {"query": "软件采购审批制度"}),
                    )
                )
            ]
        )

    meter = smoke.Meter(tmp_path / "fixture-only-budget.json")
    report = {"scenarios": []}
    url = smoke.isolated_url(os.environ["DATABASE_URL"])
    import sys

    asyncio.run(
        smoke.execute(
            url,
            None,
            meter,
            report,
            ("submit_drift",),
            replay_transport=httpx.MockTransport(replay),
        ),
        loop_factory=asyncio.SelectorEventLoop if sys.platform == "win32" else None,
    )
    (result,) = report["scenarios"]
    assert result["status"] == "passed", result.get("reason")
    assert result["prepare_status"] == "ready"
    assert (result["stock_before"], result["stock_after"]) == (3, 1)
    assert result["submit_status"] == 409
    assert result["submit_rejection"] == smoke.CONDITION_NOT_MET
    assert result["rechecks"] == [dict(session_locked=True, in_transaction=True, stock_after=1)]
    assert result["dry_run_preview_delta"] == 1
    assert result["before"] == result["after"]


@pytest.mark.integration
def test_paid_verifier_entrypoint():
    """Opt in explicitly only after coordinators release the paid-model lane."""
    import os

    if os.getenv("CASEFLOW_STAGE4_PAID_SMOKE") != "1":
        pytest.skip("paid smoke requires CASEFLOW_STAGE4_PAID_SMOKE=1")
    scenario = os.getenv("CASEFLOW_STAGE4_SCENARIO")
    args = ["--live", "--scenario", scenario] if scenario else ["--live"]
    assert smoke.main(args) == 0
