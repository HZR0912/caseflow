"""P6 real API/PostgreSQL/OPA/worker and MCP persistent MockCorp boundary."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from tests.test_access_lifecycle_integration import advance, fixture
from tests.test_asset_inventory_integration import assets, closed, opa_server  # noqa: F401
from tests.test_p0_p1_http_closure import auth

pytestmark = pytest.mark.integration


async def intake(c, *, mode="offboarding", effective=None, actor="emp", **extra):
    body = dict(
        business_type=mode,
        target_person_id="emp",
        text="本人申请离职交接",
        auto_execute=True,
        proposed_effective_at=(effective or datetime.now(UTC) - timedelta(minutes=1)).isoformat(),
        **extra,
    )
    key = str(uuid4())
    response = await c["client"].post(
        "/v1/personnel/requests", headers={**auth(actor), "Idempotency-Key": key}, json=body
    )
    assert response.status_code == 200, response.text
    replay = await c["client"].post(
        "/v1/personnel/requests", headers={**auth(actor), "Idempotency-Key": key}, json=body
    )
    assert replay.status_code == 200 and replay.json()["id"] == response.json()["id"]
    return response.json()


async def detail(c, row, actor="emp"):
    response = await c["client"].get("/v1/personnel/requests/" + row["id"], headers=auth(actor))
    assert response.status_code == 200, response.text
    return response.json()


async def confirm(c, row, effective=None):
    response = await c["client"].post(
        f"/v1/personnel/requests/{row['id']}/hr-confirmation",
        headers=auth("hr"),
        json=dict(
            expected_version=row["version"],
            effective_at=(effective or datetime.now(UTC) - timedelta(minutes=1)).isoformat(),
            departure_type="resignation",
            employment_status="confirmed_active"
            if row["mode"] == "role_change"
            else "confirmed_departing",
        ),
    )
    assert response.status_code == 200, response.text
    return response.json()


async def handover(c, row):
    await c["jobs"].run("personnel:" + row["id"])
    row = await detail(c, row)
    assert row["reason"] is None, row["reason"]
    assert row["status"] == "waiting_receivers", row
    recipients = [
        dict(
            system=key.split("/", 1)[0],
            resource_id=key.split("/", 1)[1],
            account_id=key.split("/", 1)[0] + "-2",
        )
        for key in row["required_recipients"]
    ]
    response = await c["client"].put(
        f"/v1/personnel/requests/{row['id']}/recipients",
        headers=auth("hr"),
        json=dict(expected_version=row["version"], recipients=recipients),
    )
    assert response.status_code == 200, response.text
    row = response.json()
    for recipient in recipients:
        response = await c["client"].post(
            f"/v1/personnel/requests/{row['id']}/acceptance",
            headers=auth("peer"),
            json=dict(
                expected_version=row["version"],
                account_id=recipient["account_id"],
                resource_key=recipient["system"] + "/" + recipient["resource_id"],
            ),
        )
        assert response.status_code == 200, response.text
    response = await c["client"].post(
        f"/v1/personnel/requests/{row['id']}/handover-review",
        headers=auth("lead"),
        json=dict(
            expected_version=row["version"],
            reason="Source handover reviewed",
            failure_policy="manual_receipt_bound_restore_preserve_common",
        ),
    )
    assert response.status_code == 200, response.text
    await c["jobs"].run("personnel:" + row["id"])
    return await detail(c, row)


async def test_employee_offboarding_handover_and_actual_four_stage_effects(assets):  # noqa: F811
    c = assets
    await fixture(c)
    row = await intake(c)
    assert row["status"] == "waiting_hr"
    denied = await c["client"].get("/v1/personnel/requests/" + row["id"], headers=auth("other"))
    assert denied.status_code == 403
    row = await confirm(c, row)
    row = await handover(c, row)
    assert row["execution"] and row["execution"]["current_gate"] == "foundation", row
    execution = await c["client"].get(
        "/v1/approval-requests/" + row["execution"]["id"], headers=auth("finance")
    )
    assert execution.status_code == 200, execution.text
    execution = execution.json()
    for gate in ("foundation", "access", "finance", "identity"):
        result = await advance(c, execution, gate)
        assert result["status"] != "blocked", result
    state = c["store"].snapshot(c["tenant"])
    uid = c["asset_ids"]["users"][1]
    assert not state["users"][uid]["active"]
    assert c["asset_ids"]["members"][1] not in state["members"]
    assert not state["seats"][c["asset_ids"]["seats"][1]]["active"]
    assert (
        state["tickets"][c["asset_ids"]["tickets"][1]]["assignee_id"] == c["asset_ids"]["users"][2]
    )
    row = await detail(c, row)
    assert row["execution"]["status"] == "succeeded", row
    assert len(row["execution"]["effects"]) == 5
    handed = [i for i in row["checklist"] if i["destination"] == "transfer"]
    assert len(handed) == 2 and all(i["execution_status"] == "confirmed" for i in handed)
    assert not any(i["destination"] == "blocked" for i in row["checklist"])
    await c["jobs"].run("personnel:" + row["id"])
    await c["jobs"].run(execution["id"])
    assert len((await detail(c, row))["execution"]["effects"]) == 5


async def test_future_offboarding_is_durably_parked_without_writes(assets):  # noqa: F811
    c = assets
    await fixture(c)
    due = datetime.now(UTC) + timedelta(days=1)
    row = await confirm(c, await intake(c, effective=due), due)
    before = c["store"].snapshot(c["tenant"])
    await c["jobs"].run("personnel:" + row["id"])
    result = await detail(c, row)
    assert result["status"] == "waiting_effective" and not result["execution"]
    assert "personnel:" + row["id"] not in await c["jobs"].due()
    assert c["store"].snapshot(c["tenant"]) == before


async def test_receiver_departure_and_protected_account_block_execution(assets):  # noqa: F811
    c = assets
    await fixture(c)
    row = await confirm(c, await intake(c))
    row = await handover(c, row)
    async with c["service"].connection() as conn:
        await conn.execute(
            "UPDATE org_members SET active=false WHERE tenant=%s AND id='peer'", (c["tenant"],)
        )
    response = await c["client"].get(
        "/v1/approval-requests/" + row["execution"]["id"], headers=auth("finance")
    )
    execution = response.json()
    result = await advance(c, execution, "foundation")
    assert result["status"] == "blocked", result
    state = c["store"].snapshot(c["tenant"])
    assert state["users"][c["asset_ids"]["users"][1]]["active"]
    assert not (await detail(c, row))["execution"]["effects"]


@pytest.mark.parametrize("kind", ["service", "emergency"])
async def test_protected_non_personnel_account_blocks_before_first_write(assets, kind):  # noqa: F811
    c = assets
    await fixture(c)
    uid = c["asset_ids"]["users"][1]
    async with c["service"].connection() as conn:
        account = await (
            await conn.execute(
                "SELECT version,data FROM mockcorp_accounts "
                "WHERE tenant=%s AND system='identity' AND external_id=%s",
                (c["tenant"], uid),
            )
        ).fetchone()
    response = await c["client"].put(
        "/v1/assets/accounts",
        headers=auth("security"),
        json=dict(
            system="identity",
            **{k: v for k, v in account["data"].items() if k in {"sessions", "sessions_complete"}},
            external_id=uid,
            department_id="front",
            identity_user_id=uid,
            kind=kind,
            protected=True,
            protection_reasons=["P6 protected account regression"],
            receive_eligible=False,
            expected_version=account["version"],
        ),
    )
    assert response.status_code == 200, response.text
    before = c["store"].snapshot(c["tenant"])
    row = await confirm(c, await intake(c))
    await c["jobs"].run("personnel:" + row["id"])
    row = await detail(c, row)
    assert not row["execution"] and row["status"] == "manual_required", row
    assert row["reason"]
    assert c["store"].snapshot(c["tenant"]) == before


async def test_departing_employee_credential_is_not_used_for_remaining_reclamation(assets):  # noqa: F811
    c = assets
    await fixture(c)
    row = await handover(c, await confirm(c, await intake(c)))
    c["holder"][0] = c["holder"][0].model_copy(
        update={
            "auth_credentials": [
                i.model_copy(update={"active": False}) if i.user_id == "emp" else i
                for i in c["holder"][0].auth_credentials
            ],
        }
    )
    response = await c["client"].get(
        "/v1/approval-requests/" + row["execution"]["id"],
        headers=auth("finance"),
    )
    execution = response.json()
    for gate in ("foundation", "access", "finance", "identity"):
        result = await advance(c, execution, gate)
        assert result["status"] != "blocked", result
    response = await c["client"].get(
        "/v1/personnel/requests/" + row["id"],
        headers=auth("hr"),
    )
    assert response.status_code == 200 and response.json()["execution"]["status"] == "succeeded"
    assert len(response.json()["execution"]["effects"]) == 5
    state = c["store"].snapshot(c["tenant"])
    assert not state["users"][c["asset_ids"]["users"][1]]["active"]


async def test_text_routes_to_actual_typed_intake_without_fabricated_handling(assets):  # noqa: F811
    c = assets
    before = c["store"].snapshot(c["tenant"])
    for text, mode in (
        ("本人申请离职交接", "offboarding"),
        ("我要转岗调整岗位权限", "role_change"),
    ):
        response = await c["client"].post(
            "/v1/plans/preview",
            headers=auth("emp"),
            json={"text": text},
        )
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "personnel_intake_required"
        assert response.json()["business_type"] == mode
        assert response.json()["submitted"] is False
        assert response.json()["target_person_id"] == "emp"
        assert response.json()["next_url"] == "/approvals#personnel"
    response = await c["client"].post(
        "/v1/plans/preview",
        headers=auth("emp"),
        json={"text": "为其他部门人员办理离职交接", "target_person_ids": ["back_emp"]},
    )
    assert response.status_code == 403, response.text
    assert c["store"].snapshot(c["tenant"]) == before


async def test_receiver_specialist_role_does_not_expand_department_read_scope(assets):  # noqa: F811
    c = assets
    await fixture(c)
    row = await handover(c, await confirm(c, await intake(c)))
    response = await c["client"].get(
        "/v1/personnel/requests/" + row["id"],
        headers=auth("peer"),
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert {i["system"] for i in body["checklist"]} == {"code", "ticket"}
    assert not body["events"] and not body["execution"]["effects"]
    assert body["inventory_summary"] == []
    assert body["approval_view"] is None
    assert body["corrections"] == []
    assert not body["actions"]["hr_confirm"]["allowed"]
    authorized = await detail(c, row, "hr")
    assert {s["system"] for s in authorized["inventory_summary"]} == {
        "identity",
        "code",
        "ticket",
        "money",
    }
    assert all(s["status"] in {"complete", "empty"} for s in authorized["inventory_summary"])
    assert all(s["snapshot_id"] for s in authorized["inventory_summary"])
    assert authorized["approval_view"]["id"] == row["execution"]["id"]
    c["holder"][0] = c["holder"][0].model_copy(
        update={
            "auth_credentials": [
                i.model_copy(
                    update={
                        "roles": ["security_admin"],
                        "department_id": "back",
                        "managed_departments": ["back"],
                    }
                )
                if i.user_id == "peer"
                else i
                for i in c["holder"][0].auth_credentials
            ],
        }
    )
    async with c["service"].connection() as conn:
        # Synthetic external directory move; the assigned account no longer qualifies.
        await conn.execute(
            "UPDATE org_members SET department_id='back' WHERE tenant=%s AND id='peer'",
            (c["tenant"],),
        )
    response = await c["client"].get(
        "/v1/personnel/requests/" + row["id"],
        headers=auth("peer"),
    )
    assert response.status_code == 403, response.text
