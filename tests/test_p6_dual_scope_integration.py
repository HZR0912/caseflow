"""P6 original transfer scope through HTTP, real PostgreSQL/OPA/worker/MCP."""

from datetime import UTC, datetime, timedelta

import pytest

from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p6_expiry_integration import source
from tests.test_p6_personnel_integration import confirm, detail, intake
from tests.test_stage_workflow_integration import choose

pytestmark = pytest.mark.integration
__all__ = ["closed", "opa_server"]


async def setup_transfer(
    c, department="back", *, start=True, unrelated=False, employee_owner=False
):
    grant, permanent = await source(c, employee_owner=employee_owner)
    # Real HR renewal replaces the synthetic elapsed expiry used by the source fixture.
    renewed = await c["client"].post(
        f"/v1/personnel/temporary-grants/{grant['id']}/renewal",
        headers=auth("security"),
        json={
            "expected_version": grant["grant_version"],
            "expires_at": (datetime.now(UTC) + timedelta(days=5)).isoformat(),
            "reason": "Current employment term",
        },
    )
    assert renewed.status_code == 200, renewed.text
    uid = c["store"].snapshot(c["tenant"])["members"][permanent]["user_id"]
    for path, value in (
        (
            "accounts",
            dict(
                system="ticket",
                external_id="lead-ticket",
                department_id="front",
                identity_user_id=uid,
                kind="personnel",
                protected=False,
                receive_eligible=True,
                expected_version=0,
            ),
        ),
        (
            "mappings",
            dict(system="ticket", external_id="lead-ticket", person_id="lead", expected_version=0),
        ),
    ):
        saved = await c["client"].put("/v1/assets/" + path, headers=auth("security"), json=value)
        assert saved.status_code == 200, saved.text
    identities = []
    for i in c["holder"][0].auth_credentials:
        if i.user_id == "hr":
            i = i.model_copy(update={"managed_departments": ["front", "back"]})
        if i.user_id in {"back_emp", "limited"}:
            i = i.model_copy(
                update={
                    "roles": [
                        *i.roles,
                        "security_admin",
                        *(["finance"] if i.user_id == "back_emp" else []),
                    ],
                    "managed_departments": [i.department_id],
                    "capabilities": [*i.capabilities, "assets.manage", "finance.preview_balance"],
                }
            )
        if i.user_id == "other":
            i = i.model_copy(update={"roles": [*i.roles, "security_admin"]})
        identities.append(i)
    c["holder"][0] = c["holder"][0].model_copy(update={"auth_credentials": identities})
    organization = (await c["client"].get("/v1/memory/organization", headers=auth("admin"))).json()
    organization["expected_version"] = organization.pop("version")
    if unrelated:
        from apps.mockcorp.service import MockCorp

        provider = MockCorp(c["store"], c["store"].settings)
        reply = provider.execute(
            c["tenant"],
            "code.create_repo",
            {"name": "unrelated-existing"},
            key="seed-unrelated",
            actor="seed:isolated-test",
        )
        assert reply.status == 201
        unrelated_repo = reply.body["result"]["id"]
        for who in (uid, grant["external_account_id"]):
            added = provider.execute(
                c["tenant"],
                "code.invite_member",
                {"repo_id": unrelated_repo, "user_id": who, "permission": "read"},
                key="seed-unrelated-" + who,
                actor="seed:isolated-test",
            )
            assert added.status == 201, added.body
        organization["systems"].append(
            {
                "department_id": "front",
                "kind": "repo_id",
                "resource_id": unrelated_repo,
                "owner_id": "lead",
                "is_default": False,
            }
        )
        c["unrelated_repo"] = unrelated_repo
    if department == "front":
        from apps.mockcorp.service import MockCorp

        repo = MockCorp(c["store"], c["store"].settings).execute(
            c["tenant"],
            "code.create_repo",
            {"name": "new-team-repo"},
            key="seed-new-team-repo",
            actor="seed:isolated-test",
        )
        assert repo.status == 201
        repo_id = repo.body["result"]["id"]
        organization["systems"].append(
            {
                "department_id": "front",
                "kind": "repo_id",
                "resource_id": repo_id,
                "owner_id": "lead",
                "is_default": False,
            }
        )
    else:
        repo_id = c["refs"][department, "repo_id"]
        organization["systems"].append(
            {
                "department_id": "back",
                "kind": "email_domain",
                "resource_id": "example.com",
                "owner_id": "other",
            }
        )
    saved = await c["client"].put(
        "/v1/memory/organization", headers=auth("admin"), json=organization
    )
    assert saved.status_code == 200, saved.text
    if unrelated:
        saved = await c["client"].put(
            "/v1/assets/metadata",
            headers=auth("security"),
            json={
                "system": "code",
                "resource_id": unrelated_repo,
                "department_id": "front",
                "expected_version": 0,
                "facts": {"owner_account_ids": ["permanent-owner"], "ownership_complete": True},
            },
        )
        assert saved.status_code == 200, saved.text
    from apps.mockcorp.service import MockCorp

    provider = MockCorp(c["store"], c["store"].settings)
    owner, owner_uid, manager = "permanent-owner", uid, "security"
    if department == "back":
        manager, owner = "back_emp", "destination-owner"
        created = provider.execute(
            c["tenant"],
            "identity.create_user",
            {"username": "destination_owner", "display_name": "Destination owner"},
            key="seed-target-owner",
            actor="seed:isolated-test",
        )
        assert created.status == 201, created.body
        owner_uid = created.body["result"]["id"]
        mailbox = provider.execute(
            c["tenant"],
            "identity.create_mailbox",
            {"user_id": owner_uid, "email": "destination_owner@example.com"},
            key="seed-target-owner-mail",
            actor="seed:isolated-test",
        )
        assert mailbox.status == 201, mailbox.body
        for path, value in (
            (
                "accounts",
                dict(
                    system="code",
                    external_id=owner,
                    department_id="back",
                    identity_user_id=owner_uid,
                    kind="personnel",
                    protected=False,
                    receive_eligible=True,
                    expected_version=0,
                ),
            ),
            (
                "mappings",
                dict(system="code", external_id=owner, person_id="other", expected_version=0),
            ),
        ):
            saved = await c["client"].put("/v1/assets/" + path, headers=auth(manager), json=value)
            assert saved.status_code == 200, saved.text
    joined = provider.execute(
        c["tenant"],
        "code.invite_member",
        {"repo_id": repo_id, "user_id": owner_uid, "permission": "write"},
        key="seed-target-owner-member",
        actor="seed:isolated-test",
    )
    assert joined.status == 201, joined.body
    saved = await c["client"].put(
        "/v1/assets/metadata",
        headers=auth(manager),
        json={
            "system": "code",
            "resource_id": repo_id,
            "department_id": department,
            "expected_version": 0,
            "facts": {"owner_account_ids": [owner], "ownership_complete": True},
        },
    )
    assert saved.status_code == 200, saved.text
    response = await c["client"].put(
        "/v1/onboarding/templates",
        headers=auth("hr"),
        json=dict(
            department_id=department,
            job_role="destination_engineer",
            repo_id=repo_id,
            project_id=c["refs"][department, "project_id"],
            email_domain="example.com",
            permission="write",
            expected_version=0,
        ),
    )
    assert response.status_code == 200, response.text
    if not start:
        return None, grant, permanent, repo_id
    row = await confirm(
        c,
        await intake(
            c,
            mode="role_change",
            target_department_id=department,
            target_job_role="destination_engineer",
        ),
    )
    await c["jobs"].run("personnel:" + row["id"])
    row = await detail(c, row)
    assert row["reason"] is None, row
    return row, grant, permanent, repo_id


async def reviews(c, row, department="back", *, missing=None):
    if row["required_recipients"]:
        recipients = [
            {
                "system": key.split("/", 1)[0],
                "resource_id": key.split("/", 1)[1],
                "account_id": "lead-ticket" if key.startswith("ticket/") else "permanent-owner",
            }
            for key in row["required_recipients"]
        ]
        response = await c["client"].put(
            f"/v1/personnel/requests/{row['id']}/recipients",
            headers=auth("hr"),
            json={"expected_version": row["version"], "recipients": recipients},
        )
        assert response.status_code == 200, response.text
        row = response.json()
        for recipient in recipients:
            accepted = await c["client"].post(
                f"/v1/personnel/requests/{row['id']}/acceptance",
                headers=auth("lead"),
                json={
                    "expected_version": row["version"],
                    "resource_key": recipient["system"] + "/" + recipient["resource_id"],
                    "account_id": recipient["account_id"],
                },
            )
            assert accepted.status_code == 200, accepted.text
    for side, actor in (
        ("source", "lead"),
        ("destination", "other" if department == "back" else "lead"),
    ):
        if side == missing:
            continue
        response = await c["client"].post(
            f"/v1/personnel/requests/{row['id']}/department-review/{side}",
            headers=auth(actor),
            json={"expected_version": row["version"]},
        )
        assert response.status_code == 200, response.text
    response = await c["client"].post(
        f"/v1/personnel/requests/{row['id']}/handover-review",
        headers=auth("lead"),
        json={
            "expected_version": row["version"],
            "reason": "Approve exact reviewed difference and receipt restore",
            "failure_policy": "manual_receipt_bound_restore_preserve_common",
        },
    )
    assert response.status_code == 200, response.text
    await c["jobs"].run("personnel:" + row["id"])
    return await detail(c, row)


@pytest.mark.parametrize("department", ["back", "front"])
async def test_transfer_new_resource_success(closed, department):
    c = closed
    row, grant, permanent, repo_id = await setup_transfer(c, department, unrelated=True)
    before = c["store"].snapshot(c["tenant"])
    row = await reviews(c, row, department)
    assert row["execution"], row
    for _ in range(4):
        result = await c["client"].get(
            "/v1/approval-requests/" + row["execution"]["id"], headers=auth("finance")
        )
        execution = result.json()
        if execution["status"] == "succeeded":
            break
        gate = execution["current_gate"]
        actor = (
            "lead"
            if gate == "foundation"
            else "security"
            if gate == "access"
            else "back_emp"
            if department == "back"
            else "limited"
        )
        approved = await choose(c, execution, actor, gate)
        assert approved.status_code == 200, (actor, gate, approved.text, execution)
        await c["jobs"].run(execution["id"])
        current = await detail(c, row)
        if current["execution"]["status"] in {"blocked", "running", "queued"}:
            import json

            print(json.dumps(current, default=str, ensure_ascii=False, indent=2))
            async with c["service"].connection() as conn:
                print(
                    await (
                        await conn.execute(
                            "SELECT status,last_error FROM background_jobs WHERE request_id=%s",
                            (execution["id"],),
                        )
                    ).fetchone()
                )
            raise AssertionError("Transfer worker blocked: " + str(current["reason"]))
    row = await detail(c, row)
    assert row["status"] == "completed", row
    state = c["store"].snapshot(c["tenant"])
    assert permanent in state["members"]
    unrelated_members = {
        mid: m for mid, m in before["members"].items() if m["repo_id"] == c["unrelated_repo"]
    }
    assert unrelated_members and all(
        state["members"].get(mid) == m for mid, m in unrelated_members.items()
    )
    assert (
        len(
            [
                m
                for m in state["members"].values()
                if m["repo_id"] == repo_id and m["user_id"] == grant["external_account_id"]
            ]
        )
        == 1
    )
    assert all(u["active"] for u in state["users"].values())
    async with c["service"].connection() as conn:
        person = await (
            await conn.execute(
                "SELECT department_id,manager_id FROM org_members WHERE tenant=%s AND id='emp'",
                (c["tenant"],),
            )
        ).fetchone()
        hr = await (
            await conn.execute(
                "SELECT job_role FROM hr_personnel_records WHERE tenant=%s AND person_id='emp'",
                (c["tenant"],),
            )
        ).fetchone()
        ledger = await (
            await conn.execute(
                "SELECT * FROM onboarding_temporary_grants WHERE tenant=%s AND request_id=%s",
                (c["tenant"], row["execution"]["id"]),
            )
        ).fetchall()
    assert person == {
        "department_id": department,
        "manager_id": "other" if department == "back" else "lead",
    }
    assert hr["job_role"] == "destination_engineer"
    assert len(ledger) == 1 and ledger[0]["source_receipt_key"]
    async with c["service"].connection() as conn:
        accounts = await (
            await conn.execute(
                "SELECT a.department_id,a.data->>'department_id' AS declared_department "
                "FROM mockcorp_accounts a "
                "JOIN asset_account_links l USING(tenant,system,external_id) "
                "WHERE a.tenant=%s AND l.person_id='emp' AND l.status='confirmed'",
                (c["tenant"],),
            )
        ).fetchall()
    assert accounts and all(
        a["department_id"] == a["declared_department"] == department for a in accounts
    )
    me = await c["client"].get("/v1/approval-requests/identity", headers=auth("emp"))
    assert me.status_code == 200 and me.json()["department_id"] == department, me.text
    observed = await c["client"].post(
        "/v1/assets/inventories",
        headers=auth("back_emp" if department == "back" else "finance"),
        json={"person_id": "emp"},
    )
    assert observed.status_code == 200 and observed.json()["complete"], observed.text
    observed_members = [
        r for r in observed.json()["systems"]["code"]["items"] if r["resource_type"] == "membership"
    ]
    assert {r["facts"]["repo_id"] for r in observed_members} == {repo_id, c["unrelated_repo"]}
    if department == "back":
        denied = await c["client"].post(
            "/v1/assets/inventories", headers=auth("security"), json={"person_id": "emp"}
        )
        assert denied.status_code == 403, denied.text
    # The real transfer receipt is accepted by the existing single-grant expiry
    # workflow, including after the directory department changes. Only time is faulted.
    async with c["service"].connection() as conn:
        await conn.execute(
            "UPDATE onboarding_temporary_grants SET expires_at=issued_at+interval '1 second' "
            "WHERE id=%s",
            (ledger[0]["id"],),
        )
    import asyncio

    await asyncio.sleep(1.1)
    authorized = await c["client"].post(
        f"/v1/personnel/temporary-grants/{ledger[0]['id']}/expiry-authorization",
        headers=auth("other" if department == "back" else "security"),
        json={"expected_version": ledger[0]["grant_version"]},
    )
    assert authorized.status_code == 200, authorized.text
    from core.access_lifecycle.personnel import stable_id

    expiry_id = stable_id(f"expiry:{ledger[0]['id']}:{ledger[0]['grant_version']}")
    assert "personnel:" + expiry_id in await c["jobs"].due()
    await c["jobs"].run("personnel:" + expiry_id)
    expired = await detail(c, {"id": expiry_id})
    assert expired["execution"] and expired["reason"] is None, expired
    await c["jobs"].run(expired["execution"]["id"])
    final = c["store"].snapshot(c["tenant"])
    assert not any(
        m["repo_id"] == repo_id and m["user_id"] == grant["external_account_id"]
        for m in final["members"].values()
    )
    assert all(final["members"].get(mid) == m for mid, m in unrelated_members.items())
    assert final["users"][grant["external_account_id"]]["active"]
    async with c["service"].connection() as conn:
        status = await (
            await conn.execute(
                "SELECT status FROM onboarding_temporary_grants WHERE id=%s", (ledger[0]["id"],)
            )
        ).fetchone()
    assert status["status"] == "expired"


@pytest.mark.parametrize("missing", ["source", "destination"])
async def test_valid_target_template_does_not_replace_department_approval(closed, missing):
    c = closed
    row, _, _, _ = await setup_transfer(c)
    before = c["store"].snapshot(c["tenant"])
    denied = await c["client"].post(
        f"/v1/personnel/requests/{row['id']}/department-review/destination",
        headers=auth("lead"),
        json={"expected_version": row["version"]},
    )
    assert denied.status_code == 403, denied.text
    row = await reviews(c, row, missing=missing)
    assert (
        row["execution"] is None
        and row["reason"] == "personnel_role_department_review_required_or_changed"
    ), row
    assert c["store"].snapshot(c["tenant"]) == before


async def at_new_access(c, department="front"):
    row, grant, permanent, repo_id = await setup_transfer(c, department)
    before = c["store"].snapshot(c["tenant"])
    row = await reviews(c, row, department)
    while True:
        response = await c["client"].get(
            "/v1/approval-requests/" + row["execution"]["id"], headers=auth("finance")
        )
        execution = response.json()
        gate = execution["current_gate"]
        if gate == "new_access":
            return row, grant, permanent, repo_id, before, execution
        assert gate in {"foundation", "access"}, execution
        approved = await choose(c, execution, "lead" if gate == "foundation" else "security", gate)
        assert approved.status_code == 200, approved.text
        await c["jobs"].run(execution["id"])
        row = await detail(c, row)
        assert row["execution"]["status"] != "blocked", row


@pytest.mark.parametrize("block", [None, "third_party", "expired"])
async def test_declined_new_access_receipt_restore_or_explicit_block(closed, block):
    c = closed
    row, grant, permanent, repo_id, before, execution = await at_new_access(c)
    rejected = await choose(c, execution, "limited", "new_access", decision="reject")
    assert rejected.status_code == 200, rejected.text
    await c["jobs"].run(execution["id"])
    partial = c["store"].snapshot(c["tenant"])
    old = next(
        m for m in before["members"].values() if m["user_id"] == grant["external_account_id"]
    )
    assert old["id"] not in partial["members"] and permanent in partial["members"]
    assert not any(
        m["repo_id"] == repo_id and m["user_id"] == old["user_id"]
        for m in partial["members"].values()
    )
    if block:
        async with c["service"].connection() as conn:
            if block == "third_party":
                # External ABA fault after the receipt: content remains deleted,
                # but its revision advances. No successful business effect is fabricated.
                await conn.execute(
                    "UPDATE mockcorp_resource_versions SET version=version+1 "
                    "WHERE tenant=%s AND collection='members' AND resource_id=%s",
                    (c["tenant"], old["id"]),
                )
            else:
                await conn.execute(
                    "UPDATE onboarding_temporary_grants SET "
                    "expires_at=issued_at+interval '1 second' "
                    "WHERE id=%s",
                    (grant["id"],),
                )
    response = await c["client"].post(
        f"/v1/personnel/requests/{row['id']}/recovery",
        headers=auth("finance"),
        json={"expected_version": row["version"]},
    )
    assert response.status_code == 200, response.text
    recovery = response.json()
    if block:
        assert (
            recovery["status"] == "blocked"
            and recovery["reason"]
            and recovery["execution_id"] is None
        ), recovery
        assert c["store"].snapshot(c["tenant"]) == partial
    else:
        assert recovery["status"] == "awaiting_approval" and recovery["execution_id"], str(recovery)
        result = await c["client"].get(
            "/v1/approval-requests/" + recovery["execution_id"], headers=auth("finance")
        )
        restored = result.json()
        approved = await choose(c, restored, "security", "access")
        assert approved.status_code == 200, approved.text
        await c["jobs"].run(restored["id"])
        result = await detail(c, row)
        assert result["recovery"]["execution_status"] == "succeeded", result
        assert result["status"] == "recovery_completed", result
        assert c["store"].snapshot(c["tenant"]) == before
        await c["jobs"].run(restored["id"])
        assert c["store"].snapshot(c["tenant"]) == before
    async with c["service"].connection() as conn:
        hr = await (
            await conn.execute(
                "SELECT job_role FROM hr_personnel_records WHERE tenant=%s AND person_id='emp'",
                (c["tenant"],),
            )
        ).fetchone()
        effects = await (
            await conn.execute(
                "SELECT receipt_key FROM mockcorp_asset_effects WHERE request_id=%s",
                (execution["id"],),
            )
        ).fetchall()
    assert hr["job_role"] == "engineer"
    assert len(effects) == 1 and effects[0]["receipt_key"]


@pytest.mark.parametrize("fault", ["lost_response", "worker_crash"])
async def test_new_grant_reconciles_one_effect_and_ledger_after_restart(closed, monkeypatch, fault):
    from core.tools.mcp_gateway import McpToolGateway

    c = closed
    row, _, _, _, _, execution = await at_new_access(c)
    approved = await choose(c, execution, "limited", "new_access")
    assert approved.status_code == 200, approved.text
    original = McpToolGateway.call

    class WorkerCrash(BaseException):
        pass

    async def faulted(gateway, step, arguments, key, *, dry_run=False):
        if step.operation == "code.grant_member" and fault == "lost_response":
            gateway.exit_after_commit = True
        result = await original(gateway, step, arguments, key, dry_run=dry_run)
        if (
            step.operation == "code.grant_member"
            and fault == "worker_crash"
            and result.status == "succeeded"
        ):
            raise WorkerCrash()
        return result

    with monkeypatch.context() as patch:
        patch.setattr(McpToolGateway, "call", faulted)
        if fault == "worker_crash":
            with pytest.raises(WorkerCrash):
                await c["jobs"].run(execution["id"])
        else:
            await c["jobs"].run(execution["id"])
    # Fresh worker service, original encrypted plan/credential, journal and cf7 keys.
    from core.jobs.service import BackgroundJobs
    from core.tools.execution import RetryPolicy

    restarted = BackgroundJobs(
        c["service"],
        lambda: c["holder"][0],
        retry=RetryPolicy(base_delay=0, max_delay=0, max_inline_delay=0),
    )
    await restarted.run(execution["id"])
    await restarted.due()
    await restarted.run(execution["id"])
    current = await detail(c, row)
    assert current["status"] == "completed", current
    async with c["service"].connection() as conn:
        effects = await (
            await conn.execute(
                "SELECT * FROM mockcorp_asset_effects WHERE request_id=%s "
                "AND operation='code.grant_member'",
                (execution["id"],),
            )
        ).fetchall()
        grants = await (
            await conn.execute(
                "SELECT * FROM onboarding_temporary_grants WHERE request_id=%s", (execution["id"],)
            )
        ).fetchall()
    assert len(effects) == len(grants) == 1
    assert grants[0]["source_receipt_key"] == effects[0]["receipt_key"]
