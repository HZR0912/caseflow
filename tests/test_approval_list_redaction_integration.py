"""Regression tests for #8: scope execution logs in ApprovalService.list()."""

from __future__ import annotations

import json
import os
from uuid import uuid4

import httpx
import psycopg
import pytest
import pytest_asyncio
from apps.api.approvals import get_approval_service
from apps.api.approvals import router as approvals_router
from apps.api.auth import get_current_subject
from apps.api.main import approval_error
from core.graph.approval_service import ApprovalError, ApprovalService
from core.graph.onboarding import PlanningRequest
from core.memory.models import OrganizationWrite
from core.memory.organization import OrganizationService
from core.memory.service import MemoryService
from core.policy.opa_client import PolicyDecision, PolicyQuery, PolicySubject
from fastapi import FastAPI
from psycopg.types.json import Jsonb

from tests.test_planning import TEXT, TODAY, invoke

pytestmark = pytest.mark.integration


class ListScopePolicy:
    async def authorize(self, query: PolicyQuery) -> PolicyDecision:
        subject = query.subject
        if query.action in {
            "organization.read",
            "organization.write",
            "memory.read",
            "memory.write",
            "approval.create",
        }:
            return PolicyDecision(allow=True, reason="allowed_for_test")
        if query.action == "approval.read":
            return PolicyDecision(
                allow=subject.has_role("team_lead", "admin"),
                reason="role_read_scope",
            )
        return PolicyDecision(allow=False, reason="denied_by_default")


@pytest_asyncio.fixture
async def list_scope_env(approval_connections):
    url = os.getenv("DATABASE_URL")
    if not url:
        pytest.skip("DATABASE_URL required")
    tenant = "list-redact-" + uuid4().hex
    other_tenant = "list-redact-other-" + uuid4().hex
    policy = ListScopePolicy()
    service = ApprovalService(url, policy, pool=approval_connections)
    org = OrganizationService(MemoryService(service))

    admin = PolicySubject(id="admin", role="admin", tenant=tenant)
    other_admin = PolicySubject(id="other-admin", role="admin", tenant=other_tenant)
    owner = PolicySubject(id="emp-fe", role="employee", tenant=tenant)
    peer = PolicySubject(id="emp-peer", role="employee", tenant=tenant)
    lead_fe = PolicySubject(id="lead-fe", role="team_lead", tenant=tenant)
    lead_be = PolicySubject(id="lead-be", role="team_lead", tenant=tenant)
    outsider = PolicySubject(id="lead-other", role="team_lead", tenant=other_tenant)

    await org.put(
        admin,
        OrganizationWrite(
            expected_version=0,
            departments=[
                {"id": "frontend", "name": "前端"},
                {"id": "backend", "name": "后端"},
            ],
            members=[
                {"id": "emp-fe", "department_id": "frontend", "manager_id": "lead-fe"},
                {"id": "emp-peer", "department_id": "frontend", "manager_id": "lead-fe"},
                {"id": "lead-fe", "department_id": "frontend", "is_lead": True},
                {"id": "lead-be", "department_id": "backend", "is_lead": True},
            ],
            systems=[],
        ),
    )
    await org.put(
        other_admin,
        OrganizationWrite(
            expected_version=0,
            departments=[{"id": "frontend", "name": "外租户前端"}],
            members=[{"id": "lead-other", "department_id": "frontend", "is_lead": True}],
            systems=[],
        ),
    )

    snapshot, _, _, _ = await invoke()

    async def prepare():
        return snapshot

    created_executed = await service.create(
        PlanningRequest(text=TEXT, today=TODAY),
        owner,
        str(uuid4()),
        prepare,
    )
    created_pending = await service.create(
        PlanningRequest(text=TEXT, today=TODAY),
        owner,
        str(uuid4()),
        prepare,
    )

    synthetic_markers = {
        "step_key": f"cf7:synth-step-{uuid4().hex}",
        "receipt_key": f"cf7:synth-receipt-{uuid4().hex}",
        "payment_receipt_key": f"cf7:synth-pay-{uuid4().hex}",
        "idempotency_key": f"cf7:synth-idem-{uuid4().hex}",
        "saga_key": f"cf7:synth-saga-{uuid4().hex}",
        "provider_token": f"synth-cred-token-{uuid4().hex}",
        "call_id": f"synth-call-id-{uuid4().hex}",
    }
    raw_journal = {
        "request_id": created_executed["id"],
        "plan_hash": created_executed["plan_hash"],
        "status": "partial_success",
        "compensation_executed": True,
        "summary": {
            "completed": ["s1"],
            "failed": ["s2"],
            "compensated": ["s1"],
            "retained": [],
            "not_started": [],
            "unknown": [],
            "compensation_unknown": [],
            "manual": ["s2"],
        },
        "steps": [
            {
                "step_id": "s1",
                "operation": "money.create_order",
                "status": "succeeded",
                "attempts": 1,
                "key": synthetic_markers["step_key"],
                "receipt_key": synthetic_markers["receipt_key"],
                "payment_receipt_key": synthetic_markers["payment_receipt_key"],
                "idempotency_key": synthetic_markers["idempotency_key"],
                "events": [{"call_id": synthetic_markers["call_id"], "status": 201}],
                "result": {
                    "order_id": "ord-synth-1",
                    "provider_token": synthetic_markers["provider_token"],
                },
            }
        ],
        "saga": {
            "status": "manual_required",
            "steps": [
                {
                    "step_id": "s1",
                    "key": synthetic_markers["saga_key"],
                    "events": [{"call_id": synthetic_markers["call_id"]}],
                    "result": {"provider_token": synthetic_markers["provider_token"]},
                }
            ],
        },
    }
    with psycopg.connect(url) as conn:
        conn.execute(
            "INSERT INTO execution_runs(request_id, journal) VALUES (%s, %s)",
            (created_executed["id"], Jsonb(raw_journal)),
        )

    try:
        yield {
            "service": service,
            "owner": owner,
            "peer": peer,
            "lead_fe": lead_fe,
            "lead_be": lead_be,
            "outsider": outsider,
            "executed_id": created_executed["id"],
            "pending_id": created_pending["id"],
            "markers": synthetic_markers,
        }
    finally:
        with psycopg.connect(url) as conn:
            for t in (tenant, other_tenant):
                ids = conn.execute(
                    "SELECT id FROM approval_requests WHERE tenant=%s", (t,)
                ).fetchall()
                for (request_id,) in ids:
                    for table in ("checkpoint_writes", "checkpoint_blobs", "checkpoints"):
                        conn.execute(
                            f"DELETE FROM {table} WHERE thread_id=%s", ("approval:" + request_id,)
                        )
                conn.execute("DELETE FROM approval_requests WHERE tenant=%s", (t,))
                conn.execute("DELETE FROM org_members WHERE tenant=%s", (t,))
                conn.execute("DELETE FROM org_departments WHERE tenant=%s", (t,))


async def test_list_scopes_execution_log_and_preserves_visibility_boundaries(list_scope_env):
    env = list_scope_env
    service = env["service"]
    markers = env["markers"]

    active_subject: list[PolicySubject] = [env["owner"]]
    app = FastAPI()
    app.add_exception_handler(ApprovalError, approval_error)
    app.include_router(approvals_router)
    app.dependency_overrides[get_approval_service] = lambda: service
    app.dependency_overrides[get_current_subject] = lambda: active_subject[0]

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for viewer in (env["owner"], env["lead_fe"]):
            active_subject[0] = viewer
            resp = await client.get("/v1/approval-requests")
            assert resp.status_code == 200
            payload = resp.json()
            serialized = json.dumps(payload, ensure_ascii=False)
            for label, marker in markers.items():
                assert marker not in serialized, f"{label} leaked for {viewer.id}"
            assert "cf7:" not in serialized

            by_id = {item["id"]: item for item in payload["items"]}
            assert set(by_id) == {env["executed_id"], env["pending_id"]}

            executed = by_id[env["executed_id"]]
            assert executed["execution"] == {
                "status": "partial_success",
                "compensation_executed": True,
                "summary": {
                    "completed": ["s1"],
                    "failed": ["s2"],
                    "compensated": ["s1"],
                    "retained": [],
                    "not_started": [],
                    "unknown": [],
                    "compensation_unknown": [],
                    "manual": ["s2"],
                },
            }
            assert "steps" not in executed["execution"]
            assert "saga" not in executed["execution"]
            assert executed["summary"]["employee_count"] >= 1

            pending = by_id[env["pending_id"]]
            assert pending["execution"] is None

        for denied_viewer in (env["peer"], env["lead_be"], env["outsider"]):
            active_subject[0] = denied_viewer
            resp = await client.get("/v1/approval-requests")
            assert resp.status_code == 200
            assert resp.json()["items"] == []
