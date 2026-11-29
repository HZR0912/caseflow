"""Read-only pytest evidence for synthetic tenants before fixture teardown.

Use -p scripts.p9_evidence and CASEFLOW_P9_EVIDENCE in verify_integration.
No credentials, raw snapshots, free text or model traces are exported.
"""

import hashlib
import json
import os
from pathlib import Path

import psycopg
import pytest
from psycopg.rows import dict_row

QUERIES = {
    "requests": "SELECT id,status,current_gate,plan_hash FROM approval_requests "
    "WHERE tenant=%s ORDER BY id",
    "gates": "SELECT request_id,gate_id,status,contract_digest FROM approval_gates "
    "WHERE tenant=%s ORDER BY request_id,ordinal",
    "ledger": "SELECT id,entry_type,order_id,amount_cents,balance_after_cents,idempotency_key "
    "FROM mockcorp_ledger WHERE tenant=%s ORDER BY id",
    "audit": "SELECT id,request_id,action,prev_hash,entry_hash FROM audit_events "
    "WHERE tenant=%s ORDER BY id",
    "receipts": "SELECT key,fingerprint,status_code FROM mockcorp_receipts "
    "WHERE tenant=%s ORDER BY key",
}
RESOURCE_FIELDS = {
    "active",
    "user_id",
    "repo_id",
    "assignee_id",
    "owner_id",
    "owner_ids",
    "order_id",
    "status",
    "permission",
    "quantity",
    "total_cents",
}


def pytest_collection_finish(session):
    directory = os.environ.get("CASEFLOW_P9_EVIDENCE")
    if directory:
        output = Path(directory)
        output.mkdir(parents=True, exist_ok=True)
        (output / "collection.json").write_text(
            json.dumps([item.nodeid for item in session.items], indent=2) + "\n",
            encoding="utf-8",
        )


def capture(context):
    url = os.environ["DATABASE_URL"]
    if "/caseflow_verify_" not in url:
        raise RuntimeError("P9 evidence requires an isolated verification database")
    tenant = context["tenant"]
    state = context["store"].snapshot(tenant)
    resources = {
        name: {
            key: {field: value for field, value in row.items() if field in RESOURCE_FIELDS}
            for key, row in rows.items()
        }
        for name, rows in state.items()
        if isinstance(rows, dict) and all(isinstance(row, dict) for row in rows.values())
    }
    with psycopg.connect(url, row_factory=dict_row) as conn:
        conn.execute("SET TRANSACTION READ ONLY")
        tables = {
            name: conn.execute(query, (tenant,)).fetchall() for name, query in QUERIES.items()
        }
    return {
        "tenant": tenant,
        "balance_cents": state.get("balance_cents"),
        "resources": resources,
        "resource_counts": {name: len(rows) for name, rows in resources.items()},
        **tables,
    }


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item):
    directory = os.environ.get("CASEFLOW_P9_EVIDENCE")
    context = item.funcargs.get("closed")
    if not directory or context is None:
        return (yield)
    before = capture(context)
    try:
        return (yield)
    finally:
        after = capture(context)
        result = {"nodeid": item.nodeid, "before": before, "after": after}
        result["resource_delta"] = {
            name: {
                "added": sorted(set(rows) - set(before["resources"].get(name, {}))),
                "removed": sorted(set(before["resources"].get(name, {})) - set(rows)),
            }
            for name, rows in after["resources"].items()
        }
        output = Path(directory)
        output.mkdir(parents=True, exist_ok=True)
        key = hashlib.sha256(item.nodeid.encode()).hexdigest()[:20]
        (output / f"{key}.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8"
        )
