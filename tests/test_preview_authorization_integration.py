"""Preview boundary: real PostgreSQL, OPA HTTP and both production ASGI apps."""

import base64
import json
import time
from contextlib import contextmanager
from copy import deepcopy

import httpx
import pytest
from core.graph.contracts import Plan, PlanStep
from core.memory.models import OrganizationWrite
from core.memory.organization import OrganizationService
from core.memory.service import MemoryService
from core.tools.preview_auth import (
    HEADER,
    PreviewAuthorization,
    PreviewSigner,
    digest,
    step_bindings,
)

from tests.test_p0_p1_http_closure import (
    auth,
    decision,
    set_inactive,
    submit,
)
from tests.test_p0_p1_http_closure import (
    closed as closed,
)
from tests.test_p0_p1_http_closure import (
    opa_server as opa_server,
)

pytestmark = pytest.mark.integration


def captured(c):
    plan, headers = c["preview_calls"][-1]
    return deepcopy(plan), {
        "Authorization": headers["authorization"],
        HEADER: headers[HEADER.lower()],
    }


def signer(c):
    return PreviewSigner(c["holder"][0].provider_grant_secret.get_secret_value())


def grant_from(headers):
    return PreviewAuthorization.model_validate_json(
        base64.urlsafe_b64decode(headers[HEADER].split(".")[0])
    )


@contextmanager
def record_supplier_sql(c, monkeypatch):
    """Record real SQL without replacing PostgreSQL results or transactions."""
    statements = []
    connect = c["store"]._connect

    class Connection:
        def __init__(self, conn):
            self.conn = conn

        def execute(self, query, params=None):
            statements.append((query, params))
            return self.conn.execute(query, params)

        def __getattr__(self, key):
            return getattr(self.conn, key)

    @contextmanager
    def recording():
        with connect() as conn:
            yield Connection(conn)

    with monkeypatch.context() as patch:
        patch.setattr(c["store"], "_connect", recording)
        yield statements


def business_reads(statements):
    return [q for q, _ in statements if "mockcorp_state" in q]


def receipt_count(c):
    with c["store"]._connect() as conn:
        return conn.execute(
            "SELECT count(*) FROM mockcorp_receipts WHERE tenant=%s", (c["tenant"],)
        ).fetchone()[0]


async def edit_org(c, transform):
    org = OrganizationService(MemoryService(c["service"]))
    current = await org.get(c["subjects"]["admin"])
    transform(current)
    await org.put(
        c["subjects"]["admin"],
        OrganizationWrite(
            expected_version=current["version"],
            departments=current["departments"],
            members=current["members"],
            systems=current["systems"],
        ),
    )


def finance_read_capability(c, enabled=True):
    settings = c["holder"][0]
    c["holder"][0] = settings.model_copy(
        update={
            "auth_credentials": [
                item.model_copy(
                    update={
                        "capabilities": ["procurement.approve_high_amount"]
                        + (["finance.preview_balance"] if enabled else [])
                    }
                )
                if item.user_id == "finance"
                else item
                for item in settings.auth_credentials
            ]
        }
    )


def order_plan(amount=1):
    return Plan(
        steps=[
            PlanStep(
                id="order",
                operation="money.create_order",
                arguments={"item": "seat", "quantity": 1, "unit_price_cents": amount},
                risk="high",
                reversibility="compensable",
                rollback="refund",
            )
        ]
    )


async def test_unsigned_preview_cannot_probe_balance_or_foreign_projects(closed):
    c = closed
    before = c["store"].snapshot(c["tenant"])
    assert (await c["provider"].get("/v1/state", headers=auth("emp"))).status_code == 403
    for amount in (1, 10000001):
        response = await c["provider"].post(
            "/v1/preview", headers=auth("emp"), json=order_plan(amount).model_dump(mode="json")
        )
        assert response.status_code == 403, response.text
    for target in (c["refs"]["back", "project_id"], "unknown_project"):
        plan = Plan(
            steps=[
                PlanStep(
                    id="ticket",
                    operation="ticket.create_ticket",
                    arguments={"project_id": target, "title": "Probe"},
                    risk="low",
                    reversibility="irreversible",
                    rollback="manual",
                )
            ]
        )
        response = await c["provider"].post(
            "/v1/preview", headers=auth("emp"), json=plan.model_dump(mode="json")
        )
        assert response.status_code == 403, response.text
    assert c["store"].snapshot(c["tenant"]) == before


async def test_employee_preview_is_scoped_repeatable_and_has_no_financial_reads(
    closed, monkeypatch
):
    c = closed
    before, receipts = c["store"].snapshot(c["tenant"]), receipt_count(c)
    for amount in (1, 10000001):
        with record_supplier_sql(c, monkeypatch) as sql:
            row = await submit(c, amount=amount, count=1)
        preview = row["snapshot"]["preview"]
        assert preview["ok"] is False and preview["ready_for_approval"] is True
        assert (
            next(s for s in preview["steps"] if s["step_id"] == "p1_order")["status"]
            == "pending_financial_review"
        )
        assert "insufficient_funds" not in json.dumps(preview)
        assert business_reads(sql) and all("balance_cents" not in q for q in business_reads(sql))
        assert all("SELECT state FROM" not in q for q in business_reads(sql))
        assert all(
            "users" not in str(params) and "members" not in str(params)
            for q, params in sql
            if "mockcorp_state" in q
        )
        plan, headers = captured(c)
        for _ in range(2):
            replay = await c["provider"].post("/v1/preview", json=plan, headers=headers)
            assert replay.status_code == 200, replay.text
            assert replay.json() == preview
    assert c["store"].snapshot(c["tenant"]) == before
    assert receipt_count(c) == receipts
    logs = c["store"].oplog(c["tenant"])["items"]
    assert all(
        r["dry_run"] and r["idempotency_key"] is None
        for r in logs
        if r["operation"] == "plan.preview"
    )
    # The original approval/execution path still works with explicit pending checks.
    small = await submit(c, amount=1, count=1)
    approved = await c["client"].post(
        f"/v1/approval-requests/{small['id']}/decision", json=decision(small), headers=auth("lead")
    )
    assert approved.status_code == 200, approved.text
    executed = await c["client"].post(
        f"/v1/approval-requests/{small['id']}/execute", headers=auth("lead")
    )
    assert executed.status_code == 200 and executed.json()["status"] == "succeeded", executed.text


async def test_plan_subject_scope_and_purpose_tampering_are_denied_before_read(closed, monkeypatch):
    c = closed
    await submit(c, amount=1, count=1)
    plan, headers = captured(c)
    alternatives = []
    for target in (c["refs"]["back", "project_id"], "unknown_project"):
        changed = deepcopy(plan)
        next(s for s in changed["steps"] if s["operation"] == "ticket.create_ticket")["arguments"][
            "project_id"
        ] = target
        alternatives.append(changed)
    for field, value in (("unit_price_cents", 10000001), ("quantity", 2), ("item", "other")):
        changed = deepcopy(plan)
        next(s for s in changed["steps"] if s["operation"] == "money.create_order")["arguments"][
            field
        ] = value
        alternatives.append(changed)
    changed = deepcopy(plan)
    changed["warnings"].append("different plan")
    alternatives.append(changed)
    changed = deepcopy(plan)
    changed["steps"][0]["id"] = "other_step"
    for step in changed["steps"]:
        step["depends_on"] = [
            "other_step" if s == plan["steps"][0]["id"] else s for s in step["depends_on"]
        ]
        for value in step["arguments"].values():
            if isinstance(value, dict) and value.get("step") == plan["steps"][0]["id"]:
                value["step"] = "other_step"
    alternatives.append(changed)
    with record_supplier_sql(c, monkeypatch) as sql:
        for changed in alternatives:
            response = await c["provider"].post("/v1/preview", json=changed, headers=headers)
            assert response.status_code == 403, response.text
        assert (
            await c["provider"].post("/v1/preview", json=plan, headers={**headers, **auth("peer")})
        ).status_code == 403
        grant = grant_from(headers)
        # Client modification has no server signature, even if every declared digest matches.
        raw = grant.model_dump(mode="json")
        raw["scope"]["financial_feedback"] = True
        token = (
            base64.urlsafe_b64encode(json.dumps(raw).encode()).decode()
            + "."
            + headers[HEADER].split(".")[1]
        )
        assert (
            await c["provider"].post("/v1/preview", json=plan, headers={**headers, HEADER: token})
        ).status_code == 403
        assert not business_reads(sql)
    # A preview grant never substitutes for a write-call or compensation grant.
    for path, body in (
        ("/v1/money/orders", {"item": "seat", "quantity": 1, "unit_price_cents": 1}),
        ("/v1/compensations", {"operation": "identity.create_user", "source_key": "none"}),
    ):
        denied = await c["provider"].post(
            path,
            json=body,
            headers={**auth("service"), "X-Caseflow-Call-Authorization": headers[HEADER]},
        )
        assert denied.status_code == 403


async def test_cross_tenant_preview_grant_cannot_be_reused(closed, monkeypatch):
    c = closed
    await submit(c)
    plan, headers = captured(c)
    settings = c["holder"][0]
    c["holder"][0] = settings.model_copy(
        update={
            "auth_credentials": [
                item.model_copy(update={"tenant": "other_tenant"})
                if item.user_id == "emp"
                else item
                for item in settings.auth_credentials
            ]
        }
    )
    with record_supplier_sql(c, monkeypatch) as sql:
        denied = await c["provider"].post("/v1/preview", json=plan, headers=headers)
        assert denied.status_code == 403
        assert not business_reads(sql)


async def test_expiry_and_restart_do_not_renew_preview_authorization(closed, monkeypatch):
    from apps.api.settings import get_settings
    from apps.mockcorp.main import create_app

    c = closed
    await submit(c)
    plan, headers = captured(c)
    grant = grant_from(headers)
    expired = signer(c).sign(
        grant.model_copy(update={"issued_at": time.time() - 240, "expires_at": time.time() - 120})
    )
    # A fresh provider process/app holds no state that can renew or broaden this token.
    app = create_app(c["store"], c["store"].settings)
    app.dependency_overrides[get_settings] = lambda: c["holder"][0]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://provider"
    ) as client:
        assert (await client.post("/v1/preview", json=plan, headers=headers)).status_code == 200
        with record_supplier_sql(c, monkeypatch) as sql:
            for _ in range(2):
                response = await client.post(
                    "/v1/preview", json=plan, headers={**headers, HEADER: expired}
                )
                assert (
                    response.status_code == 403
                    and response.json()["detail"] == "preview_authorization_expired"
                )
            assert not business_reads(sql)


@pytest.mark.parametrize("revoke", ["directory", "credentials", "department", "resource_scope"])
async def test_current_authority_is_rechecked_for_every_preview(closed, monkeypatch, revoke):
    c = closed
    await submit(c)
    plan, headers = captured(c)
    if revoke == "directory":
        await set_inactive(c, "emp")
    elif revoke == "credentials":
        settings = c["holder"][0]
        c["holder"][0] = settings.model_copy(
            update={
                "auth_credentials": [
                    item.model_copy(update={"role": "intern"}) if item.user_id == "emp" else item
                    for item in settings.auth_credentials
                ]
            }
        )
    else:

        def change(org):
            for member in org["members"]:
                if revoke == "department" and member["id"] == "emp":
                    member["department_id"] = "back"
            if revoke == "resource_scope":
                # Use the business organization API; it forbids inactive Owners.
                # Moving/removing a resource from the authorized department is
                # the supported way to revoke that department's preview scope.
                org["systems"] = [
                    s
                    for s in org["systems"]
                    if not (s["department_id"] == "front" and s["kind"] == "project_id")
                ]

        await edit_org(c, change)
    with record_supplier_sql(c, monkeypatch) as sql:
        response = await c["provider"].post("/v1/preview", json=plan, headers=headers)
        assert response.status_code == 403, response.text
        assert not business_reads(sql)


async def test_financial_feedback_requires_current_explicit_business_permission(
    closed, monkeypatch
):
    c = closed
    await submit(c, who="finance", amount=10000001, count=1)
    plan, headers = captured(c)
    assert grant_from(headers).scope.financial_feedback is False
    finance_read_capability(c)
    # This is the actual PlanningRequest API, not a public grant-minting endpoint.
    from tests.test_planning import TEXT, TODAY

    body = {
        "text": TEXT,
        "today": TODAY.isoformat(),
        "facts": {
            "department_id": "front",
            "permission": "read",
            "role": "employee",
            "employees": [{"name": "Finance Test", "username": "finance_test"}],
            "quantity": 1,
            "repo_id": c["refs"]["front", "repo_id"],
            "project_id": c["refs"]["front", "project_id"],
            "email_domain": "example.com",
            "start_date": "2026-10-28",
            "end_date": "2026-12-31",
            "paid_item": "seat",
            "unit_price_cents": 10000001,
        },
    }
    with record_supplier_sql(c, monkeypatch) as sql:
        response = await c["client"].post("/v1/plans/preview", headers=auth("finance"), json=body)
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "clarify"
        assert any(
            s.get("code") == "insufficient_funds" for s in response.json()["preview"]["steps"]
        )
        assert any("balance_cents" in q for q in business_reads(sql))
    plan, headers = captured(c)
    assert grant_from(headers).scope.financial_feedback is True
    finance_read_capability(c, enabled=False)
    with record_supplier_sql(c, monkeypatch) as sql:
        assert (
            await c["provider"].post("/v1/preview", json=plan, headers=headers)
        ).status_code == 403
        assert not business_reads(sql)


@pytest.mark.parametrize("target", ["back", "unknown"])
async def test_planner_cannot_issue_cross_scope_resource_grants(closed, monkeypatch, target):
    c = closed
    from tests.test_planning import TEXT, TODAY

    before_calls = len(c["preview_calls"])
    response = await c["client"].post(
        "/v1/plans/preview",
        headers=auth("emp"),
        json={
            "text": TEXT,
            "today": TODAY.isoformat(),
            "facts": {
                "department_id": "front",
                "repo_id": c["refs"]["front", "repo_id"],
                "project_id": c["refs"]["back", "project_id"] if target == "back" else "unknown",
            },
        },
    )
    assert response.status_code == 403, response.text
    assert len(c["preview_calls"]) == before_calls


@pytest.mark.parametrize("failure", ["offline", "undefined", "invalid", "deny"])
async def test_preview_policy_failure_cannot_reach_business_reads(closed, monkeypatch, failure):
    c = closed
    await submit(c)
    plan, headers = captured(c)
    if failure == "offline":
        c["holder"][0] = c["holder"][0].model_copy(
            update={"opa_url": "http://127.0.0.1:1", "opa_timeout_s": 0.1}
        )
    else:
        # Real supplier + DB, with an explicitly injected bad OPA HTTP response.
        import core.tools.provider_auth as policy_module

        original = policy_module._CurrentPolicy._authorize

        def broken(self, query):
            if failure == "deny":
                from core.policy.opa_client import PolicyDecision

                return PolicyDecision(allow=False, reason="revoked")
            transport = httpx.MockTransport(
                lambda req: httpx.Response(
                    200, json={} if failure == "undefined" else {"result": {"allow": "yes"}}
                )
            )
            with httpx.Client(transport=transport) as client:
                saved, self.client = self.client, client
                try:
                    return original(self, query)
                finally:
                    self.client = saved

        monkeypatch.setattr(policy_module._CurrentPolicy, "_authorize", broken)
    with record_supplier_sql(c, monkeypatch) as sql:
        response = await c["provider"].post("/v1/preview", json=plan, headers=headers)
        assert response.status_code == (403 if failure == "deny" else 503), response.text
        assert not business_reads(sql)


async def test_supplier_rechecks_even_a_server_signed_out_of_scope_plan(closed, monkeypatch):
    """Test-only signer exercises the independent supplier check, not public issuance."""
    c = closed
    await submit(c, count=1)
    body, headers = captured(c)
    grant = grant_from(headers)
    for target in (c["refs"]["back", "project_id"], "unknown_project"):
        altered = deepcopy(body)
        next(s for s in altered["steps"] if s["operation"] == "ticket.create_ticket")["arguments"][
            "project_id"
        ] = target
        plan = Plan.model_validate(altered)
        token = signer(c).sign(
            grant.model_copy(
                update={
                    "plan_digest": digest(plan.model_dump(mode="json")),
                    "steps": step_bindings(plan),
                    "scope": grant.scope.model_copy(update={"projects": [target]}),
                }
            )
        )
        with record_supplier_sql(c, monkeypatch) as sql:
            response = await c["provider"].post(
                "/v1/preview", json=altered, headers={**headers, HEADER: token}
            )
            assert response.status_code == 403
            assert response.json()["detail"] == "preview_scope_forbidden"
            assert not business_reads(sql)
    # A signed but unauthorized financial scope is independently recomputed too.
    token = signer(c).sign(
        grant.model_copy(
            update={"scope": grant.scope.model_copy(update={"financial_feedback": True})}
        )
    )
    with record_supplier_sql(c, monkeypatch) as sql:
        response = await c["provider"].post(
            "/v1/preview", json=body, headers={**headers, HEADER: token}
        )
        assert response.status_code == 403
        assert not business_reads(sql)


async def test_live_demo_uses_scoped_http_preview_in_isolated_database(closed, monkeypatch):
    import scripts.w5_plan_demo as demo

    c = closed
    # Preserve the dependency callable identity used by FastAPI SubjectDep.
    # Configure the script the same way as a real process instead of replacing it.
    monkeypatch.setenv("OPA_URL", c["holder"][0].opa_url)
    monkeypatch.setenv(
        "PROVIDER_GRANT_SECRET", c["holder"][0].provider_grant_secret.get_secret_value()
    )
    for scenario, expected in (("success", "awaiting_approval"), ("conflict", "clarify")):
        result = await demo.run_scenario(scenario, live=True)
        assert result["status"] == expected, result
