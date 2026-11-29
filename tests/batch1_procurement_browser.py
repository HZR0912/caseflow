"""Batch 1 acceptance. Run via scripts.verify_integration in a copy without .env."""

import asyncio
import json
import os
import shutil
import subprocess
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
import pytest_asyncio

from tests.p7_browser_acceptance import ROOT, ProcurementApplication
from tests.test_p0_p1_http_closure import closed, opa_server
from tests.test_p7_procurement_integration import procurement

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration


def classify_business_writes(effects, application_writes):
    """Separate workflow records and verification calls from supplier execution."""
    execution_writes = {
        "orders": effects["orders"],
        "seats": effects["seats"],
        "balance_cents": effects["balance_cents"],
        "journal_total_cents": effects["journal_total_cents"],
        "receipts": effects["receipts"],
    }
    verification_calls = {
        "supplier_formal_quotes": effects["formal_quotes"],
    }
    zero_business_writes = all(value == 0 for value in execution_writes.values())
    return {
        "application_requests": application_writes,
        "execution": execution_writes,
        "verification": verification_calls,
        "total_execution_writes": sum(
            value for key, value in execution_writes.items() if key != "balance_cents"
        ),
        "zero_execution_writes": zero_business_writes,
        "zero_business_writes": zero_business_writes,
    }


@pytest_asyncio.fixture
async def live(procurement, request):
    assert not (ROOT / ".env").exists(), "Use a source snapshot without .env"
    db = urlsplit(os.environ["DATABASE_URL"])
    assert db.hostname == "127.0.0.1" and db.path.startswith("/caseflow_verify_")
    assert urlsplit(os.environ["REDIS_URL"]).hostname == "127.0.0.1"
    assert os.environ["ASSISTANT_MODEL_ENABLED"] == "false"
    assert os.environ["PLANNING_PROVIDERS"] == "[]"
    app = ProcurementApplication(procurement)
    app.output = (
        ROOT / "tmp" / "batch1-procurement-browser" / f"{request.node.name}-{uuid4().hex[:8]}"
    )
    app.output.mkdir(parents=True)
    app.env.update(
        ASSISTANT_MODEL_ENABLED="false",
        ASSISTANT_BUDGET_USD="0",
        ASSISTANT_BUDGET_UNLIMITED="false",
        OTEL_EXPORTER_OTLP_TRACES_ENDPOINT="",
        LANGFUSE_PUBLIC_KEY="",
        LANGFUSE_SECRET_KEY="",
    )
    print(f"Batch 1 raw evidence: {app.output}", flush=True)
    try:
        await app.start_supplier()
        await app.start_api()
        ready = await app.client.get("/readyz")
        assert ready.status_code == 200, ready.text
        # Stop at initial submission: deliberately run no worker or approvals.
        yield app
    finally:
        await app.close()


async def read_effects(live):
    c = live.c
    async with c["service"].connection() as conn:
        rows = await (
            await conn.execute(
                "SELECT id, requester, status, snapshot->'procurement' AS procurement "
                "FROM approval_requests WHERE tenant=%s ORDER BY id",
                (c["tenant"],),
            )
        ).fetchall()
        counts = await (
            await conn.execute(
                "SELECT (SELECT count(*) FROM memory_sessions WHERE tenant=%s "
                "AND kind='business_conversation_v2') AS conversations, "
                "(SELECT count(*) FROM mockcorp_receipts WHERE tenant=%s) AS receipts",
                (c["tenant"], c["tenant"]),
            )
        ).fetchone()
        links = await (
            await conn.execute(
                "SELECT s.request_id FROM assistant_submissions s JOIN memory_sessions m "
                "ON m.id=s.session_id WHERE m.tenant=%s ORDER BY s.request_id",
                (c["tenant"],),
            )
        ).fetchall()
    state = c["store"].snapshot(c["tenant"])
    journal = live.c["store"].ledger(c["tenant"])
    return rows, counts, state, journal, [str(link["request_id"]) for link in links]


async def run_browser(live, case, **scenario_inputs):
    runtime = live.output / "browser-runtime"
    runtime.mkdir()
    node = shutil.which("node")
    assert node, "Node and installed Playwright required"
    with (live.output / "browser.log").open("wb") as log:
        result = await asyncio.to_thread(
            subprocess.run,
            [node, str(ROOT / "scripts/batch1_procurement_browser.mjs")],
            cwd=ROOT,
            env={
                **os.environ,
                "TMP": str(runtime),
                "TEMP": str(runtime),
                "CASEFLOW_BATCH1_BROWSER": json.dumps(
                    dict(origin=live.url, output=str(live.output), case=case, **scenario_inputs)
                ),
            },
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=75,
            check=False,
        )
    path = live.output / "browser.json"
    assert path.is_file(), (result.returncode, live.output)
    return result.returncode, json.loads(path.read_text(encoding="utf-8"))


async def verify_browser_case(live, case, *, submits, conversations=0):
    before_rows, before_counts, before_state, before_ledger, before_links = await read_effects(live)
    assert not before_rows and not before_links and before_counts["conversations"] == 0
    outage = case.endswith("-unavailable")
    if outage:
        live.stop(live.supplier)
    try:
        code, report = await run_browser(live, case)
    finally:
        if outage:
            await live.start_supplier()
    rows, counts, state, ledger, links = await read_effects(live)
    effects = {
        "requests": len(rows),
        "conversations": counts["conversations"] - before_counts["conversations"],
        "receipts": counts["receipts"] - before_counts["receipts"],
        "orders": len(state["orders"]) - len(before_state["orders"]),
        "seats": len(state["seats"]) - len(before_state["seats"]),
        "balance_cents": state["balance_cents"] - before_state["balance_cents"],
        "journal_total_cents": ledger["journal_total_cents"] - before_ledger["journal_total_cents"],
        "formal_quotes": (live.output / "supplier.log")
        .read_text(encoding="utf-8")
        .count('"POST /v1/money/quotes HTTP/'),
    }
    persisted = []
    for row in rows:
        frozen = row["procurement"] or {}
        persisted.append(
            {
                "id": str(row["id"]),
                "storage_status": row["status"],
                "purpose": frozen.get("purpose"),
                "total_cents": frozen.get("total_cents"),
                "lines": [
                    {"item_id": q["item_id"], "quantity": q["quantity"]}
                    for q in frozen.get("quotes", [])
                ],
                "assignments": frozen.get("assignments"),
            }
        )
    (live.output / "persistence.json").write_text(
        json.dumps(
            {"effects": effects, "requests": persisted, "assistant_linked_requests": links},
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    browser_calls = report.get("calls", [])
    application_writes = max(0, len(rows) - len(before_rows))
    business_writes = classify_business_writes(effects, application_writes)
    zero_business_writes = business_writes["zero_business_writes"]
    (live.output / "network-and-result.json").write_text(
        json.dumps(
            {
                "scenario": case,
                "result": report.get("result"),
                "browser_exit_code": code,
                "origin": live.url,
                "source_snapshot_without_env": True,
                "worker_started": False,
                "first_submission_boundary": (
                    "stop immediately after initial submission; no worker or approvals"
                ),
                "application_number": report.get("request_id"),
                "frozen_demand": {
                    "purpose": report.get("purpose"),
                    "total_cents": 16500 if submits else None,
                    "lines": [{"item_id": "ci-seat", "quantity": 3}] if submits else [],
                    "assignments": {"ci-seat": []} if submits else {},
                },
                "assistant_submission_links": links,
                "network_calls": browser_calls,
                "verification_calls": report.get("verification_calls", {}),
                "zero_business_writes_scope": (
                    "supplier-side execution only; excludes application requests and "
                    "formal quote verification"
                ),
                "business_writes": business_writes,
                "zero_business_writes": zero_business_writes,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    assert effects["receipts"] == 0
    assert state == before_state and ledger == before_ledger
    if not submits:
        assert not rows and not links
        assert effects["formal_quotes"] == 0
        assert report.get("verification_calls", {}).get("formal_quotes") == 0
    else:
        assert report.get("verification_calls", {}).get("formal_quotes") == 1
        assert effects["formal_quotes"] == 1
    assert zero_business_writes
    assert code == 0 and report["result"] == "passed", (live.output, report.get("error"))
    assert effects["conversations"] == conversations
    if submits:
        assert len(rows) == 1
        row = rows[0]
        assert str(row["id"]) == report["request_id"]
        # The workspace writes through an outer transaction; the public staged
        # view is separately required to be awaiting_approval in the browser.
        assert row["status"] == ("submitted" if conversations else "awaiting_approval")
        assert row["requester"] == "emp"
        assert links == ([report["request_id"]] if conversations else [])
        frozen = row["procurement"]
        assert frozen["purpose"] == report["purpose"]
        assert frozen["total_cents"] == 16_500
        assert [(q["item_id"], q["quantity"]) for q in frozen["quotes"]] == [("ci-seat", 3)]
        assert frozen["assignments"] == {"ci-seat": []}


async def test_first_batch_buy_three_then_find_original(live):
    await verify_browser_case(live, "assistant-to-workbench", submits=True, conversations=1)


async def test_t12_prepare_four_preserves_pending_three(live):
    await verify_browser_case(live, "t12-revision", submits=True, conversations=1)
    from tests.test_p7_procurement_integration import decide, detail

    rows, *_ = await read_effects(live)
    rid = str(rows[0]["id"])
    original = await detail(live.c, rid)
    approved = await decide(live.c, rid, original["plan_hash"], original["current_gate"], "lead")
    assert approved.status_code == 200, approved.text
    after_approval = await detail(live.c, rid)
    assert after_approval["status"] == "queued"


async def test_first_batch_workspace_save_and_discard_without_submitting(live):
    await verify_browser_case(live, "workspace-save-discard", submits=False, conversations=1)


async def test_t12_replaced_request_explains_without_new_effects(live):
    _, counts, supplier, ledger, _ = await read_effects(live)
    code, report = await run_browser(live, "t12-replaced")
    rows, after, current_supplier, current_ledger, _ = await read_effects(live)
    evidence = {
        "scenario": "t12-replaced",
        "result": report["result"],
        "browser_exit_code": code,
        "network_calls": report["calls"],
        "original_id": report.get("request_id"),
        "request_ids": [str(row["id"]) for row in rows],
        "orders_delta": len(current_supplier["orders"]) - len(supplier["orders"]),
        "receipts_delta": after["receipts"] - counts["receipts"],
        "balance_delta_cents": current_supplier["balance_cents"] - supplier["balance_cents"],
        "ledger_unchanged": current_ledger == ledger,
    }
    (live.output / "network-and-result.json").write_text(
        json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    assert code == 0, report.get("error")
    assert after["receipts"] == counts["receipts"]
    assert (current_supplier, current_ledger) == (supplier, ledger)


async def test_t12_explicit_separate_demand_starts_one_seat_draft(live):
    await verify_browser_case(live, "t12-separate", submits=True, conversations=2)


async def test_t12_followups_with_linked_parent_and_child(live):
    from tests.test_t12_revision_integration import linked_requests

    sid, parent, child = await linked_requests(live.c)
    before, counts, supplier, ledger, links = await read_effects(live)
    assert set(links) == {parent, child}
    code, report = await run_browser(live, "t12-linked", session=sid, ids=[parent, child])
    after, current, state, journal, new_links = await read_effects(live)
    evidence = {
        "scenario": "t12-linked",
        "result": report["result"],
        "browser_exit_code": code,
        "request_ids": links,
        "requests_unchanged": after == before and new_links == links,
        "conversations_delta": current["conversations"] - counts["conversations"],
        "receipts_delta": current["receipts"] - counts["receipts"],
        "supplier_unchanged": state == supplier,
        "ledger_unchanged": journal == ledger,
        "network_calls": report["calls"],
    }
    (live.output / "network-and-result.json").write_text(
        json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    assert code == 0, report.get("error")
    assert (after, new_links, state, journal) == (before, links, supplier, ledger)
    assert current == {**counts, "conversations": counts["conversations"] + 1}


async def test_first_batch_workspace_two_tabs_conflict_without_submitting(live):
    await verify_browser_case(live, "workspace-two-tabs", submits=False, conversations=1)


async def test_t11_confirm_lookup_same_key_and_conflict_without_purchase(live):
    await verify_browser_case(live, "t11", submits=True)


@pytest.mark.parametrize(
    "case",
    [
        "price-followup",
        "price-empty-incomplete",
        "price-unavailable",
        "inventory",
        "policy",
        "conditional-no-stock",
        "conditional-unavailable",
        "ack-only",
        "negative-intent",
    ],
)
async def test_first_batch_read_only_assistant_entry(live, case):
    await verify_browser_case(live, case, submits=False)
