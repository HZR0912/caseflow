"""Opt-in interactive MockCorp rehearsal, held until an explicit stop file.

This is a live session, not a passing acceptance test while it is still running.
The parent scripts.verify_integration owns database creation and final cleanup.
"""

import asyncio
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest
from apps.api.settings import Settings
from core.assistant.model import ConfiguredModel

from tests.p7_browser_acceptance import ProcurementApplication
from tests.test_p0_p1_http_closure import auth, closed, opa_server  # noqa: F401
from tests.test_p7_procurement_integration import procurement  # noqa: F401

pytestmark = pytest.mark.integration


async def verify_demo_startup_probe(client, store, tenant: str) -> None:
    """Verify demo readiness without creating orders or charging balance."""
    initial = store.snapshot(tenant)

    readyz = await client.get("/readyz")
    assert readyz.status_code == 200, readyz.text
    readyz_body = readyz.json()
    assert readyz_body["database"] == "ok" and readyz_body["directory"] == "ok", readyz_body

    hr_quote = await client.post(
        "/v1/procurement/quote",
        headers=auth("hr"),
        json={"item_id": "ci-seat", "quantity": 1},
    )
    assert hr_quote.status_code == 200, hr_quote.text

    for actor in ("emp", "lead"):
        caps = await client.get("/v1/workspace/capabilities", headers=auth(actor))
        assert caps.status_code == 200, f"{actor} login check failed: {caps.text}"
        caps_body = caps.json()
        assert caps_body["member_active"] is True, caps_body
        if actor == "emp":
            assert caps_body["can_request_procurement"] is True, caps_body
        else:
            assert caps_body["can_review_requests"] is True, caps_body

    emp_quote_resp = await client.post(
        "/v1/procurement/quote",
        headers=auth("emp"),
        json={"item_id": "ci-seat", "quantity": 1},
    )
    assert emp_quote_resp.status_code == 200, emp_quote_resp.text
    emp_quote = emp_quote_resp.json()
    assert emp_quote["total_cents"] == 5500, emp_quote

    conv_resp = await client.post(
        "/v1/assistant/conversations",
        headers={**auth("emp"), "Idempotency-Key": str(uuid4())},
        json={"business_type": "procurement"},
    )
    assert conv_resp.status_code in {200, 201}, conv_resp.text
    sid = conv_resp.json()["id"]

    turn_resp = await client.post(
        f"/v1/assistant/conversations/{sid}/turns",
        headers={**auth("emp"), "Idempotency-Key": str(uuid4())},
        json={
            "turn_key": str(uuid4()),
            "expected_version": 0,
            "content": "为本人申请 1 席 ci-seat（¥55.00），用于启动探针预演检查",
        },
    )
    assert turn_resp.status_code == 200, turn_resp.text

    proposal_resp = await client.post(
        f"/v1/assistant/conversations/{sid}/proposals",
        headers={**auth("emp"), "Idempotency-Key": str(uuid4())},
        json={
            "proposal_key": str(uuid4()),
            "expected_version": 1,
            "request": {
                "text": "采购",
                "purpose": "启动探针预演检查",
                "lines": [
                    {
                        "item_id": "ci-seat",
                        "quantity": 1,
                        "assignee_ids": ["emp"],
                        "quote": emp_quote["quote"],
                    }
                ],
                "expected_total_cents": 5500,
            },
        },
    )
    assert proposal_resp.status_code == 200, proposal_resp.text
    proposal = proposal_resp.json()
    assert proposal["preview"]["full_plan_preview_ready"] is True, proposal
    assert proposal["preview"]["ready_for_approval"] is True, proposal
    assert proposal["preview"]["total_cents"] == 5500, proposal

    after = store.snapshot(tenant)
    assert after == initial
    assert after["orders"] == initial["orders"]
    assert after["balance_cents"] == initial["balance_cents"]


async def test_interactive_procurement_demo(procurement):  # noqa: F811
    directory = await asyncio.to_thread(Path(os.environ["CASEFLOW_DEMO_DIRECTORY"]).resolve)
    assert directory.is_dir()
    live = ProcurementApplication(procurement)
    # The shared browser harness forces the model off. The interactive rehearsal instead
    # follows the operator's configuration unless started with --no-model.
    model = {"mode": "off", "reason": "started_with_no_model"}
    if os.environ.get("CASEFLOW_DEMO_MODEL") == "configured":
        configured = await asyncio.to_thread(Settings)
        candidate = ConfiguredModel(configured)
        reason = candidate.readiness()
        if reason is None:
            providers = [
                {**p.model_dump(mode="json"), "api_key": p.api_key.get_secret_value()}
                for p in configured.planning_providers
            ]
            live.env.update(
                PLANNING_PROVIDERS=json.dumps(providers),
                ASSISTANT_MODEL_ENABLED="true",
                ASSISTANT_BUDGET_UNLIMITED=str(configured.assistant_budget_unlimited).lower(),
                ASSISTANT_BUDGET_ID=configured.assistant_budget_id,
                ASSISTANT_BUDGET_USD=str(configured.assistant_budget_usd),
                ASSISTANT_ROUND_USD=str(configured.assistant_round_usd),
            )
            model = {
                "mode": "configured",
                "provider": candidate.name,
                "model": candidate.model,
                "cumulative_cap": "none" if candidate.uncapped() else "configured",
            }
        else:
            model = {"mode": "off", "reason": reason}
    ready = {
        "status": "starting",
        "started_at": datetime.now(UTC).isoformat(),
        "scope": "Local synthetic MockCorp procurement rehearsal; no real payment. "
        + (
            "Assistant model calls are real and billed by the provider."
            if model["mode"] == "configured"
            else "Assistant model is off."
        ),
        "assistant_model": model,
        "url": live.url + "/approvals#procurement",
        "logs": str(live.output),
        "actors": {"employee": "emp", "manager": "lead", "hr": "hr", "finance": "finance"},
    }
    try:
        await live.start()
        await verify_demo_startup_probe(live.client, procurement["store"], procurement["tenant"])
        ready.update(status="ready", api_pid=live.api.pid, worker_pid=live.worker.pid)
        (directory / "ready.json").write_text(
            json.dumps(ready, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print("Interactive demo ready: " + ready["url"], flush=True)
        while not (directory / "stop").exists():
            assert live.api.poll() is None, "demo API exited"
            assert live.worker.poll() is None, "demo worker exited"
            assert live.supplier.poll() is None, "demo supplier exited"
            await asyncio.sleep(1)
    finally:
        await live.close()
        ready.update(status="stopped", stopped_at=datetime.now(UTC).isoformat())
        (directory / "ready.json").write_text(
            json.dumps(ready, ensure_ascii=False, indent=2), encoding="utf-8"
        )
