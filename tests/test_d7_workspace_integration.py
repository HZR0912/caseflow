"""D7 projection/privacy over real PG/OPA and original P7 approvals/worker/provider."""

import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from tests.test_d2_assistant_integration import BASE, ok
from tests.test_d4_procurement_integration import commit, proposal, send
from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p7_procurement_integration import decide, detail, drive, procurement, quote, submit

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration


async def test_business_projection_is_same_for_requester_and_qualified_reviewer(procurement):
    c = procurement
    row = ok(await submit(c, [("ci-seat", 3)], expected=16500, assignee_ids=["emp"]))
    owner = await detail(c, row["id"])
    reviewer = await detail(c, row["id"], "lead")
    assert owner["business"]["fields"] == reviewer["business"]["fields"]
    assert owner["business"]["financials"] == reviewer["business"]["financials"]
    assert not owner["business"]["approval"]["can_decide"]
    assert reviewer["business"]["approval"]["can_decide"]
    from core.graph.approval_service import digest

    assert all(g["contract_digest"] == digest(g["contract"]) for g in reviewer["gates"])
    assert owner["business"]["payments"]["confirmed_paid_cents"] == 0
    assert owner["business"]["delivery"]["delivered_seats"] == 0
    assert owner["business"]["progress"]["assignment_status"] == "candidates_only"
    assert not {"入职日期", "邮箱域", "仓库权限"} & {
        f["label"] for f in owner["business"]["fields"]
    }
    listing = ok(await c["client"].get("/v1/approval-requests", headers=auth("lead")))
    assert (
        next(v for v in listing["items"] if v["id"] == row["id"])["business"]
        == reviewer["business"]
    )


@pytest.mark.parametrize("privacy_change", ["delete", "expire", "revoke_scope"])
async def test_private_conversation_never_leaks_through_business_api(procurement, privacy_change):
    c = procurement
    q = ok(await quote(c, "ci-seat", 1))
    sid, p = await proposal(c, [{"item_id": "ci-seat", "quantity": 1, "quote": q["quote"]}], 5500)
    private = "仅私人会话可见_d7_" + uuid4().hex
    # A private note predating the confirmed proposal, kept out of all business fields.
    view = ok(await c["client"].get(BASE + "/" + sid, headers=auth("emp")))
    ok(
        await send(
            c,
            f"/{sid}/turns",
            dict(turn_key=str(uuid4()), expected_version=view["version"], content=private),
        )
    )
    # The note correctly invalidates the old proposal; explicitly reconfirm the same safe request.
    request = dict(
        text="采购",
        purpose="设计研发工具",
        lines=[{"item_id": "ci-seat", "quantity": 1, "quote": q["quote"]}],
        expected_total_cents=5500,
    )
    p = ok(
        await send(
            c,
            f"/{sid}/proposals",
            dict(proposal_key=str(uuid4()), expected_version=view["version"] + 1, request=request),
        )
    )
    row = await commit(c, sid, p)
    link = f"/v1/workspace/requests/{row['id']}/assistant-link"
    assert ok(await c["client"].get(link, headers=auth("emp")))["conversation_id"] == sid
    before = (await detail(c, row["id"], "lead"))["business"]
    for actor in ("lead", "finance"):
        denied = await c["client"].get(BASE + "/" + sid, headers=auth(actor))
        assert denied.status_code == 404 and private not in denied.text
        assert ok(await c["client"].get(link, headers=auth(actor))) == {"conversation_id": None}
        response = await c["client"].get(f"/v1/approval-requests/{row['id']}", headers=auth(actor))
        assert response.status_code == 200 and private not in response.text
        assert not {"turns", "content", "session_id", "owner_id"} & set(response.json()["business"])
    if privacy_change == "delete":
        r = await c["client"].delete(BASE + "/" + sid, headers=auth("emp"))
        assert r.status_code == 200, r.text
    elif privacy_change == "expire":
        async with c["service"].connection() as conn:
            await conn.execute(
                "UPDATE memory_sessions SET expires_at=%s WHERE id=%s",
                (datetime.now(UTC) - timedelta(seconds=1), sid),
            )
    else:
        current = c["holder"][0]
        c["holder"][0] = current.model_copy(
            update={
                "auth_credentials": [
                    i.model_copy(update={"roles": ["intern"]}) if i.user_id == "emp" else i
                    for i in current.auth_credentials
                ]
            }
        )
    assert ok(await c["client"].get(link, headers=auth("emp")))["conversation_id"] is None
    response = await c["client"].get(f"/v1/approval-requests/{row['id']}", headers=auth("lead"))
    assert response.status_code == 200 and private not in response.text
    assert response.json()["business"] == before
    gone = await c["client"].get(BASE + "/" + sid, headers=auth("emp"))
    assert gone.status_code in {403, 410}, gone.text


async def test_role_label_without_real_relationship_and_cross_scope_stay_denied(procurement):
    c = procurement
    row = ok(await submit(c, [("sandbox-seat", 2)], expected=999800))
    settings = c["holder"][0]
    c["holder"][0] = settings.model_copy(
        update={
            "auth_credentials": [
                i.model_copy(update={"role": "team_lead", "managed_departments": ["front"]})
                if i.user_id == "peer"
                else i
                for i in settings.auth_credentials
            ]
        }
    )
    caps = ok(await c["client"].get("/v1/workspace/capabilities", headers=auth("peer")))
    assert "manager" not in caps["views"]["duties"]
    fake = await decide(c, row["id"], row["plan_hash"], "procurement", "peer")
    assert fake.status_code == 403, fake.text
    cross = await c["client"].get(f"/v1/approval-requests/{row['id']}", headers=auth("other"))
    assert cross.status_code in {403, 404}
    assert (await decide(c, row["id"], row["plan_hash"], "procurement", "emp")).status_code == 403
    assert (await decide(c, row["id"], row["plan_hash"], "finance", "finance")).status_code == 409
    assert not c["store"].snapshot(c["tenant"])["orders"]
    assert (
        await c["client"].get("/v1/procurement/account", headers=auth("emp"))
    ).status_code == 403
    assert (
        await c["client"].get("/v1/onboarding/personnel", headers=auth("finance"))
    ).status_code == 403


async def test_paid_unassigned_projected_from_real_receipt_and_preserved_after_cancel(procurement):
    c = procurement
    row = ok(await submit(c, [("ci-seat", 3)], expected=16500, assignee_ids=["emp"]))
    ok(await decide(c, row["id"], row["plan_hash"], "procurement", "lead"))
    assert await drive(c, row["id"]) == "blocked"
    value = await detail(c, row["id"])
    business = value["business"]
    assert business["delivery"]["delivered_seats"] == 1
    assert business["delivery"]["expected_seats"] == 3
    assert business["delivery"]["status"] == "partially_delivered"
    assert business["payments"]["confirmed_paid_cents"] == 16500
    assert business["payments"]["entries"][0]["idempotency_key"] in {
        s["key"] for s in value["execution"]["steps"] if s.get("key")
    }
    before = c["store"].snapshot(c["tenant"])
    cancelled = await c["client"].post(
        f"/v1/approval-requests/{row['id']}/cancel", headers=auth("emp")
    )
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["business"]["payments"] == business["payments"]
    assert c["store"].snapshot(c["tenant"]) == before
    assert json.dumps(business).find('"dry_run"') == -1


async def test_composite_real_leader_cannot_sign_independent_finance_gate_twice(procurement):
    c = procurement
    settings = c["holder"][0]
    c["holder"][0] = settings.model_copy(
        update={
            "auth_credentials": [
                i.model_copy(
                    update={
                        "roles": ["finance"],
                        "capabilities": [
                            *i.capabilities,
                            "procurement.approve_high_amount",
                            "inventory.finance",
                        ],
                        "approval_limit_cents": 2000000,
                    }
                )
                if i.user_id == "lead"
                else i
                for i in settings.auth_credentials
            ]
        }
    )
    row = ok(await submit(c, [("sandbox-seat", 2)], expected=999800))
    caps = ok(await c["client"].get("/v1/workspace/capabilities", headers=auth("lead")))
    assert {"manager", "finance"} <= set(caps["views"]["duties"])
    ok(await decide(c, row["id"], row["plan_hash"], "procurement", "lead"))
    assert await drive(c, row["id"]) == "awaiting_approval"
    assert not c["store"].snapshot(c["tenant"])["orders"]
    duplicate = await decide(c, row["id"], row["plan_hash"], "finance", "lead")
    assert duplicate.status_code == 403, duplicate.text
    assert not c["store"].snapshot(c["tenant"])["orders"]
    ok(await decide(c, row["id"], row["plan_hash"], "finance", "finance"))
    assert await drive(c, row["id"]) == "blocked"  # Paid stock has no assigned people.
    assert (await detail(c, row["id"]))["business"]["payments"]["confirmed_paid_cents"] == 999800
