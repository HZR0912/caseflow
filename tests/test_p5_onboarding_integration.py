"""P5 onboarding: actual API, isolated PostgreSQL, OPA, worker and MockCorp state."""

from datetime import date, datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from core.graph.onboarding import PlanningRequest
from pydantic import ValidationError

from tests.test_p0_p1_http_closure import auth, closed, opa_server

pytestmark = pytest.mark.integration
__all__ = ["closed", "opa_server"]

LOCAL = ZoneInfo("Asia/Shanghai")


def business_today():
    return datetime.now(LOCAL).date()


def test_p5_preserves_legacy_request_serialization_and_strict_business_routing():
    historical = {
        "text": "legacy onboarding",
        "today": "2026-10-28",
        "facts": {
            "employees": [{"name": "Legacy Person", "username": "legacy_person"}],
            "quantity": 1,
            "role": "engineer",
            "start_date": "2026-10-28",
            "end_date": "2026-12-31",
            "email_domain": "example.com",
            "repo_id": "legacy_repo",
            "project_id": "legacy_project",
            "permission": "read",
            "department_id": "front",
            "paid_item": None,
            "unit_price_cents": None,
            "assignment_ticket_ids": [],
        },
        "memory": None,
    }
    assert PlanningRequest.model_validate(historical).model_dump(mode="json") == historical
    with pytest.raises(ValidationError):
        PlanningRequest.model_validate({**historical, "business_type": "offboarding"})


async def prepare_person(
    c,
    person_id,
    *,
    username,
    job_role="engineer",
    employment_start=None,
):
    headers = auth("hr")
    start = employment_start or business_today() - timedelta(days=1)
    response = await c["client"].put(
        "/v1/onboarding/personnel",
        headers=headers,
        json={
            "person_id": person_id,
            "display_name": f"Trusted {person_id}",
            "username": username,
            "job_role": job_role,
            "employment_start": start.isoformat(),
            "employment_end": (start + timedelta(days=60)).isoformat(),
            "expected_version": 0,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


async def prepare_template(c, *, permission="read", job_role="engineer"):
    # Register the mail domain through the existing versioned organization API.
    headers = auth("admin")
    organization = await c["client"].get("/v1/memory/organization", headers=headers)
    assert organization.status_code == 200, organization.text
    body = organization.json()
    body["expected_version"] = body.pop("version")
    body["systems"].append(
        {
            "department_id": "front",
            "kind": "email_domain",
            "resource_id": "example.com",
            "owner_id": "lead",
        }
    )
    response = await c["client"].put("/v1/memory/organization", headers=headers, json=body)
    assert response.status_code == 200, response.text

    response = await c["client"].put(
        "/v1/onboarding/templates",
        headers=auth("hr"),
        json={
            "department_id": "front",
            "job_role": job_role,
            "repo_id": c["refs"]["front", "repo_id"],
            "project_id": c["refs"]["front", "project_id"],
            "email_domain": "example.com",
            "permission": permission,
            "expected_version": 0,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


async def p5_body(c, *, target="emp", text=None, untrusted_facts=None, employment_start=None):
    await prepare_template(c)
    person = await prepare_person(
        c, target, username=f"p5_{target}", employment_start=employment_start
    )
    body = {
        "text": text or "请为我办理入职账号、邮箱和代码访问",
        "today": business_today().isoformat(),
        "target_person_ids": [target],
        "facts": untrusted_facts or {},
    }
    preview = await c["client"].post("/v1/plans/preview", headers=auth("emp"), json=body)
    assert preview.status_code == 200, preview.text
    result = preview.json()
    assert result["status"] == "awaiting_approval", result
    assert result["onboarding_p5"]["hr_records"][0]["person_id"] == target
    assert result["onboarding_p5"]["hr_records"][0]["version"] == person["version"]
    body.update(
        auto_execute=True,
        confirmed_plan_digest=result["confirmation_digest"],
        auto_confirmation=result["auto_confirmation"],
    )
    return body, result


async def submit(c, body, *, actor="emp", key=None):
    response = await c["client"].post(
        "/v1/approval-requests",
        headers={**auth(actor), "Idempotency-Key": key or str(uuid4())},
        json=body,
    )
    assert response.status_code == 200, response.text
    return response.json()


async def decide(c, row, actor, gate):
    return await c["client"].post(
        f"/v1/approval-requests/{row['id']}/decision",
        headers=auth(actor),
        json={
            "decision": "approve",
            "reason": "P5 integration verification",
            "plan_hash": row["plan_hash"],
            "operation_id": str(uuid4()),
            "gate_id": gate,
        },
    )


async def test_employee_self_onboarding_is_hr_bound_scoped_and_idempotent(closed):
    c = closed
    body, preview = await p5_body(c, target="emp")
    current = next(e for e in preview["evidence"] if e["chunk_id"] == "access-control@2026.3#002")
    assert "不需再次点击开工" in current["quote"]
    assert "版本化 HR 确认记录" in current["quote"]
    assert not any(e["chunk_id"].startswith("access-control@2026.2#") for e in preview["evidence"])
    from core.graph.workflow import PolicyEvidence

    historical = next(
        e
        for e in PolicyEvidence().retrieve("入职开通", date(2026, 10, 28))
        if e["chunk_id"] == "access-control@2026.2#002"
    )
    assert "按冻结计划显式开工" in historical["quote"]
    for citation, version in ((current, "2026.3"), (historical, "2026.2")):
        source = await c["client"].post(
            "/v1/policies/chunk",
            headers=auth("emp"),
            json={"chunk_id": citation["chunk_id"], "quote": citation["quote"]},
        )
        assert source.status_code == 200, source.text
        original = source.json()
        assert original["version"] == version
        assert original["source"] == f"access-control@{version}.md"
        assert original["quote"] == citation["quote"]
        assert original["body"][original["char_start"] : original["char_end"]] == citation["quote"]
    mismatched = await c["client"].post(
        "/v1/policies/chunk",
        headers=auth("emp"),
        json={"chunk_id": current["chunk_id"], "quote": historical["quote"]},
    )
    assert mismatched.status_code == 409
    assert mismatched.json()["detail"] == "policy_quote_mismatch"
    user_step = next(
        s for s in preview["plan"]["steps"] if s["operation"] == "identity.create_user"
    )
    assert user_step["arguments"]["username"] == "[ACCOUNT_1]"
    assert preview["onboarding_p5"]["template_version"] == 1

    key = str(uuid4())
    row = await submit(c, body, key=key)
    replay = await submit(c, body, key=key)
    assert replay["id"] == row["id"]
    assert row["current_gate"] == "foundation"
    assert row["candidate_ids"] == ["lead"]
    assert not c["store"].snapshot(c["tenant"])["users"]

    # Requester sees the case; the authorized manager can review it; another department cannot.
    own = await c["client"].get(f"/v1/approval-requests/{row['id']}", headers=auth("emp"))
    lead = await c["client"].get(f"/v1/approval-requests/{row['id']}", headers=auth("lead"))
    other = await c["client"].get(f"/v1/approval-requests/{row['id']}", headers=auth("other"))
    assert own.status_code == lead.status_code == 200
    assert other.status_code in {403, 404}

    approved = await decide(c, row, "lead", "foundation")
    assert approved.status_code == 200, approved.text
    await c["jobs"].run(row["id"])
    detail = await c["client"].get(f"/v1/approval-requests/{row['id']}", headers=auth("emp"))
    assert detail.status_code == 200, detail.text
    assert detail.json()["status"] == "succeeded", detail.json()
    executed_keys = [step["key"] for step in detail.json()["execution"]["steps"]]
    state = c["store"].snapshot(c["tenant"])
    assert len(state["users"]) == len(state["mailboxes"]) == 1
    user_id, user = next(iter(state["users"].items()))
    assert user["username"] == "p5_emp"
    assert len(state["members"]) == len(state["tickets"]) == 1
    async with c["service"].connection() as conn:
        receipts = await (
            await conn.execute(
                "SELECT key FROM mockcorp_receipts WHERE tenant=%s AND key=ANY(%s)",
                (c["tenant"], executed_keys),
            )
        ).fetchall()
        grants = await (
            await conn.execute(
                "SELECT person_id,source_receipt_key,authority_actor,expires_at "
                "FROM onboarding_temporary_grants WHERE request_id=%s",
                (row["id"],),
            )
        ).fetchall()
    assert len(receipts) == 4
    assert len(grants) == 1
    assert grants[0]["person_id"] == "emp"
    assert grants[0]["authority_actor"] == "lead"
    assert grants[0]["source_receipt_key"]
    assert grants[0]["expires_at"].tzinfo is not None
    assert user_id
    # API retries after effects must return the original case, never try to create another person.
    replay = await submit(c, body, key=key)
    assert replay["id"] == row["id"] and replay["status"] == "succeeded"
    await c["jobs"].run(row["id"])
    assert c["store"].snapshot(c["tenant"]) == state
    duplicate = await c["client"].post(
        "/v1/approval-requests",
        headers={**auth("emp"), "Idempotency-Key": str(uuid4())},
        json=body,
    )
    assert duplicate.status_code == 409, duplicate.text
    assert duplicate.json()["detail"] == "onboarding_existing_identity_requires_reconciliation"
    assert c["store"].snapshot(c["tenant"]) == state


async def test_high_risk_access_waits_for_security_gate(closed):
    c = closed
    await prepare_template(c, permission="write")
    person = await prepare_person(c, "emp", username="p5_highrisk")
    body = {
        "text": "请为我办理入职账号、邮箱和写入代码权限",
        "today": business_today().isoformat(),
        "target_person_ids": ["emp"],
        "facts": {},
    }
    preview = await c["client"].post("/v1/plans/preview", headers=auth("emp"), json=body)
    assert preview.status_code == 200, preview.text
    assert preview.json()["onboarding_p5"]["hr_records"][0]["version"] == person["version"]
    body.update(
        auto_execute=True,
        confirmed_plan_digest=preview.json()["confirmation_digest"],
        auto_confirmation=preview.json()["auto_confirmation"],
    )
    row = await submit(c, body)
    assert [g["gate_id"] for g in row["gates"]] == ["foundation", "access"]
    assert (await decide(c, row, "lead", "foundation")).status_code == 200
    await c["jobs"].run(row["id"])
    waiting = await c["client"].get(f"/v1/approval-requests/{row['id']}", headers=auth("emp"))
    assert waiting.status_code == 200
    assert waiting.json()["status"] == "awaiting_approval"
    assert waiting.json()["current_gate"] == "access"
    state = c["store"].snapshot(c["tenant"])
    assert len(state["users"]) == len(state["mailboxes"]) == len(state["tickets"]) == 1
    assert not state["members"]

    assert (await decide(c, row, "lead", "access")).status_code == 403
    assert (await decide(c, row, "security", "access")).status_code == 200
    await c["jobs"].run(row["id"])
    final = await c["client"].get(f"/v1/approval-requests/{row['id']}", headers=auth("emp"))
    assert final.status_code == 200
    assert final.json()["status"] == "succeeded"
    assert len(c["store"].snapshot(c["tenant"])["members"]) == 1


async def test_cross_department_target_and_untrusted_personnel_are_rejected(closed):
    c = closed
    await prepare_template(c)
    hr_identity = next(i for i in c["holder"][0].auth_credentials if i.user_id == "hr")
    hr_identity.managed_departments.append("back")
    await prepare_person(c, "back_emp", username="p5_back")
    bad_body = {
        "text": "请为同事办理入职",
        "today": business_today().isoformat(),
        "target_person_ids": ["back_emp"],
        "facts": {},
    }
    response = await c["client"].post("/v1/plans/preview", headers=auth("emp"), json=bad_body)
    assert response.status_code == 403, response.text
    fake = await c["client"].put(
        "/v1/onboarding/personnel",
        headers=auth("hr"),
        json={
            "person_id": "not-an-org-member",
            "display_name": "Forged Person",
            "username": "forged_person",
            "job_role": "engineer",
            "employment_start": business_today().isoformat(),
            "employment_end": (business_today() + timedelta(days=30)).isoformat(),
            "expected_version": 0,
        },
    )
    assert fake.status_code == 403


@pytest.mark.parametrize("auto_execute", [False, True])
async def test_new_free_text_submission_cannot_create_identity(closed, auto_execute):
    c = closed
    await prepare_template(c)
    body = {
        "text": "请给任意新员工(forged_identity)开通账号邮箱和代码权限",
        "today": business_today().isoformat(),
        "facts": {
            "department_id": "front",
            "permission": "read",
            "role": "employee",
            "employees": [{"name": "任意新员工", "username": "forged_identity"}],
            "quantity": 1,
            "repo_id": c["refs"]["front", "repo_id"],
            "project_id": c["refs"]["front", "project_id"],
            "email_domain": "example.com",
            "start_date": business_today().isoformat(),
            "end_date": (business_today() + timedelta(days=30)).isoformat(),
        },
    }
    preview = await c["client"].post("/v1/plans/preview", headers=auth("emp"), json=body)
    assert preview.status_code == 200, preview.text
    if auto_execute:
        body.update(
            auto_execute=True,
            confirmed_plan_digest=preview.json()["confirmation_digest"],
            auto_confirmation=preview.json()["auto_confirmation"],
        )
    submitted = await c["client"].post(
        "/v1/approval-requests",
        headers={**auth("emp"), "Idempotency-Key": str(uuid4())},
        json=body,
    )
    assert submitted.status_code in {400, 403, 409}, submitted.text
    assert not c["store"].snapshot(c["tenant"])["users"]


@pytest.mark.parametrize(
    "facts,detail",
    [
        ({"repo_id": "untrusted_repo"}, "onboarding_confirmed_fact_mismatch:repo_id"),
        (
            {"employees": [{"name": "Forged Person", "username": "forged_person"}]},
            "onboarding_confirmed_fact_mismatch:employees",
        ),
        (
            {"paid_item": "developer-seat", "unit_price_cents": 1},
            "p7_procurement_required_for_paid_onboarding",
        ),
    ],
)
async def test_client_cannot_replace_hr_template_facts_or_enable_paid_purchase(
    closed, facts, detail
):
    c = closed
    await prepare_template(c)
    await prepare_person(c, "emp", username="p5_facts")
    response = await c["client"].post(
        "/v1/plans/preview",
        headers=auth("emp"),
        json={
            "text": "请办理入职",
            "today": business_today().isoformat(),
            "target_person_ids": ["emp"],
            "facts": facts,
        },
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == detail
    assert not c["store"].snapshot(c["tenant"])["users"]


async def test_hr_and_manager_can_prepare_only_in_scope_and_cannot_self_approve(closed):
    c = closed
    await prepare_template(c)
    await prepare_person(c, "emp", username="p5_delegated")
    listings = {}
    for actor in ("emp", "lead", "hr", "other"):
        response = await c["client"].get("/v1/onboarding/personnel", headers=auth(actor))
        assert response.status_code == 200, response.text
        listings[actor] = {item["person_id"] for item in response.json()["items"]}
    assert listings["emp"] == listings["lead"] == listings["hr"] == {"emp"}
    assert listings["other"] == set()

    body = {
        "text": "请代办本部门人员入职",
        "today": business_today().isoformat(),
        "target_person_ids": ["emp"],
        "facts": {},
    }
    manager_preview = await c["client"].post("/v1/plans/preview", headers=auth("lead"), json=body)
    assert manager_preview.status_code == 200, manager_preview.text
    assert manager_preview.json()["onboarding_p5"]["requester_id"] == "lead"
    manager_body = {
        **body,
        "auto_execute": True,
        "confirmed_plan_digest": manager_preview.json()["confirmation_digest"],
        "auto_confirmation": manager_preview.json()["auto_confirmation"],
    }
    manager_case = await submit(c, manager_body, actor="lead")
    assert manager_case["status"] == "pending_assignment"
    assert (await decide(c, manager_case, "lead", "foundation")).status_code == 403

    hr_preview = await c["client"].post("/v1/plans/preview", headers=auth("hr"), json=body)
    assert hr_preview.status_code == 200, hr_preview.text
    hr_body = {
        **body,
        "auto_execute": True,
        "confirmed_plan_digest": hr_preview.json()["confirmation_digest"],
        "auto_confirmation": hr_preview.json()["auto_confirmation"],
    }
    hr_case = await submit(c, hr_body, actor="hr")
    assert hr_case["candidate_ids"] == ["lead"]
    for path in (
        f"/v1/approval-requests/{hr_case['id']}",
        f"/v1/approval-requests/{hr_case['id']}/events",
    ):
        visible_to_target = await c["client"].get(path, headers=auth("emp"))
        assert visible_to_target.status_code == 200, visible_to_target.text
        hidden_from_peer = await c["client"].get(path, headers=auth("peer"))
        assert hidden_from_peer.status_code == 404, hidden_from_peer.text
    own_listing = await c["client"].get("/v1/approval-requests", headers=auth("emp"))
    peer_listing = await c["client"].get("/v1/approval-requests", headers=auth("peer"))
    assert own_listing.status_code == peer_listing.status_code == 200
    assert hr_case["id"] in {item["id"] for item in own_listing.json()["items"]}
    assert hr_case["id"] not in {item["id"] for item in peer_listing.json()["items"]}
    assert (await decide(c, hr_case, "lead", "foundation")).status_code == 200


@pytest.mark.parametrize("target", ["lead", "security"])
async def test_delegated_beneficiary_cannot_approve_own_onboarding(closed, target):
    c = closed
    await prepare_template(c, permission="write")
    await prepare_person(c, target, username="p5_beneficiary_" + target)
    body = {
        "text": "请代办本部门人员入职",
        "today": business_today().isoformat(),
        "target_person_ids": [target],
        "facts": {},
    }
    preview = await c["client"].post("/v1/plans/preview", headers=auth("hr"), json=body)
    assert preview.status_code == 200, preview.text
    body.update(
        auto_execute=True,
        confirmed_plan_digest=preview.json()["confirmation_digest"],
        auto_confirmation=preview.json()["auto_confirmation"],
    )
    row = await submit(c, body, actor="hr")
    if target == "lead":
        assert row["status"] == "pending_assignment", row
        assert not row["candidate_ids"]
        assert (await decide(c, row, "lead", "foundation")).status_code == 403
        assert not c["store"].snapshot(c["tenant"])["users"]
    else:
        assert (await decide(c, row, "lead", "foundation")).status_code == 200
        await c["jobs"].run(row["id"])
        waiting = await c["client"].get(f"/v1/approval-requests/{row['id']}", headers=auth("hr"))
        assert waiting.status_code == 200
        assert waiting.json()["status"] == "pending_assignment", waiting.text
        assert waiting.json()["current_gate"] == "access"
        assert not waiting.json()["candidate_ids"]
        assert (await decide(c, row, "security", "access")).status_code == 403
        assert not c["store"].snapshot(c["tenant"])["members"]


async def test_hr_record_version_change_blocks_approved_worker_before_first_effect(closed):
    c = closed
    body, _ = await p5_body(c)
    row = await submit(c, body)
    assert (await decide(c, row, "lead", "foundation")).status_code == 200
    response = await c["client"].put(
        "/v1/onboarding/personnel",
        headers=auth("hr"),
        json={
            "person_id": "emp",
            "display_name": "Trusted emp",
            "username": "p5_emp",
            "job_role": "engineer",
            "employment_start": (business_today() - timedelta(days=1)).isoformat(),
            "employment_end": (business_today() + timedelta(days=61)).isoformat(),
            "expected_version": 1,
        },
    )
    assert response.status_code == 200, response.text
    await c["jobs"].run(row["id"])
    detail = await c["client"].get(f"/v1/approval-requests/{row['id']}", headers=auth("emp"))
    assert detail.status_code == 200
    assert detail.json()["status"] == "blocked", detail.text
    assert not c["store"].snapshot(c["tenant"])["users"]
    async with c["service"].connection() as conn:
        job = await (
            await conn.execute(
                "SELECT last_error FROM background_jobs WHERE request_id=%s", (row["id"],)
            )
        ).fetchone()
    assert job["last_error"] == "onboarding_hr_authority_changed"


async def test_future_start_parks_worker_without_creating_resources(closed):
    c = closed
    today = business_today()
    body, preview = await p5_body(c, target="emp", employment_start=today + timedelta(days=1))
    assert preview["onboarding_p5"]["effective_at"].endswith("+00:00")
    row = await submit(c, body)
    approved = await decide(c, row, "lead", "foundation")
    assert approved.status_code == 200, approved.text
    await c["jobs"].run(row["id"])
    detail = await c["client"].get(f"/v1/approval-requests/{row['id']}", headers=auth("emp"))
    assert detail.status_code == 200
    assert detail.json()["status"] in {"queued", "waiting_effective_at"}
    assert not c["store"].snapshot(c["tenant"])["users"]
    async with c["service"].connection() as conn:
        job = await (
            await conn.execute(
                "SELECT status,due_at FROM background_jobs WHERE request_id=%s", (row["id"],)
            )
        ).fetchone()
    assert job["status"] == "waiting"
    assert job["due_at"].date() >= today + timedelta(days=1)


async def test_new_multi_target_submit_cannot_create_shared_personnel_progress(closed):
    c = closed
    await prepare_template(c)
    await prepare_person(c, "emp", username="p5_private_one")
    await prepare_person(c, "peer", username="p5_private_two")
    before = c["store"].snapshot(c["tenant"])
    async with c["service"].connection() as conn:
        receipts_before = await (
            await conn.execute(
                "SELECT count(*) AS total FROM mockcorp_receipts WHERE tenant=%s",
                (c["tenant"],),
            )
        ).fetchone()
    body = {
        "text": "请为本部门两位已确认人员代办入职",
        "today": business_today().isoformat(),
        "target_person_ids": ["emp", "peer"],
        "facts": {},
        "auto_execute": True,
    }
    headers = {**auth("hr"), "Idempotency-Key": str(uuid4())}
    for _ in range(2):
        response = await c["client"].post("/v1/approval-requests", headers=headers, json=body)
        assert response.status_code == 409, response.text
        assert response.json()["detail"] == "onboarding_one_person_per_request"
    assert c["store"].snapshot(c["tenant"]) == before
    async with c["service"].connection() as conn:
        requests = await (
            await conn.execute(
                "SELECT count(*) AS total FROM approval_requests WHERE tenant=%s",
                (c["tenant"],),
            )
        ).fetchone()
        receipts_after = await (
            await conn.execute(
                "SELECT count(*) AS total FROM mockcorp_receipts WHERE tenant=%s",
                (c["tenant"],),
            )
        ).fetchone()
    assert requests["total"] == 0
    assert receipts_after == receipts_before
