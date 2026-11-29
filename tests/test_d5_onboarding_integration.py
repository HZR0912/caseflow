"""D5: real PG/OPA/provider and original single-person/aggregate execution rules."""

import asyncio
from datetime import timedelta
from uuid import uuid4

import pytest

from tests.test_d2_assistant_integration import BASE, confirm, new, ok, plan, post
from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p5_onboarding_integration import business_today, prepare_person, prepare_template
from tests.test_p7_procurement_integration import decide, detail, drive, ledger, procurement, quote

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration


async def commit(c, sid, p, actor="hr"):
    confirmation = await confirm(c, sid, p, actor)
    cid = confirmation["confirmation_id"]
    result = ok(await post(c, f"/{sid}/submissions", {"confirmation_id": cid}, actor, cid))
    return await detail(c, result["request_ref"]["id"], actor)


async def setup(c, permission="read", future=False):
    await prepare_template(c, permission=permission)
    for person in ["emp", "peer"]:
        await prepare_person(
            c,
            person,
            username="d5_" + person,
            employment_start=business_today() + timedelta(days=2) if future else None,
        )


def body(person="emp", purchase=None):
    return {
        "text": "依据 HR 与岗位模板办理入职",
        "target_person_ids": [person],
        "auto_execute": True,
        "facts": {},
        **({"procurement": purchase} if purchase else {}),
    }


@pytest.mark.parametrize("mode", ["normal", "high_risk", "future", "purchase"])
async def test_original_single_person_paths_and_recovery(procurement, mode):
    c = procurement
    await setup(c, "write" if mode == "high_risk" else "read", mode == "future")
    sid = await new(c, "onboarding", "hr")
    options = ok(await c["client"].get(BASE + f"/{sid}/onboarding-options", headers=auth("hr")))
    assert options["mode"] == "structured" and all(
        p["source"]["hr_version"] == 1 for p in options["people"]
    )
    assert options["people"][0]["resources"]
    purchase = None
    if mode == "purchase":
        quotes = [ok(await quote(c, item, 1, "hr")) for item in ["sandbox-seat", "ci-seat"]]
        purchase = dict(
            purpose="入职设计工具",
            lines=[dict(item_id=q["item_id"], quantity=1, quote=q["quote"]) for q in quotes],
            expected_total_cents=sum(q["total_cents"] for q in quotes),
        )
    p = await plan(c, sid, body(purchase=purchase), who="hr")
    assert p["preview"]["onboarding"]["future_effective"] == (mode == "future")
    baseline = c["store"].snapshot(c["tenant"])
    row = await commit(c, sid, p)
    assert c["store"].snapshot(c["tenant"]) == baseline
    assert (await c["client"].get(BASE + "/" + sid, headers=auth("lead"))).status_code == 404
    assert (await decide(c, row["id"], row["plan_hash"], "foundation", "lead")).status_code == 200
    status = await drive(c, row["id"])
    if mode == "future":
        assert status != "succeeded" and c["store"].snapshot(c["tenant"]) == baseline
    elif mode == "high_risk":
        assert status == "awaiting_approval"
        assert not c["store"].snapshot(c["tenant"])["members"]
        assert (
            await decide(c, row["id"], row["plan_hash"], "access", "security")
        ).status_code == 200
        assert await drive(c, row["id"]) == "succeeded"
    elif mode == "purchase":
        assert status == "awaiting_approval"
        assert (
            await decide(c, row["id"], row["plan_hash"], "procurement", "lead")
        ).status_code == 200
        assert await drive(c, row["id"]) == "awaiting_approval"
        middle = c["store"].snapshot(c["tenant"])
        assert (
            middle["orders"] == baseline["orders"]
            and middle["balance_cents"] == baseline["balance_cents"]
        )
        assert (
            await decide(c, row["id"], row["plan_hash"], "finance", "finance")
        ).status_code == 200
        assert await drive(c, row["id"]) == "succeeded"
        account = await ledger(c)
        assert account["journal_total_cents"] == c["store"].snapshot(c["tenant"])["balance_cents"]
        delivered = (await detail(c, row["id"], "hr"))["procurement_result"]
        assert len(delivered["deliveries"]) == 2
        assert {d["person_id"] for d in delivered["deliveries"]} == {"emp"}
    else:
        assert status == "succeeded"
    saved = ok(await c["client"].get(BASE + "/" + sid, headers=auth("hr")))
    assert saved["submissions"][0]["request_ref"]["id"] == row["id"]


async def test_options_missing_homonym_dates_and_mapping_conflict(procurement):
    c = procurement
    sid = await new(c, "onboarding", "hr")
    empty = ok(await c["client"].get(BASE + f"/{sid}/onboarding-options", headers=auth("hr")))
    assert empty["waiting"] == "hr_confirmation_required"
    await setup(c)
    assert (await c["client"].get(BASE + "/" + sid, headers=auth("hr"))).status_code == 403
    sid = await new(c, "onboarding", "hr")
    # A duplicate trusted name is not a unique identity selection.
    for person in ["emp", "peer"]:
        response = await c["client"].put(
            "/v1/onboarding/personnel",
            headers=auth("hr"),
            json=dict(
                person_id=person,
                display_name="同名",
                username="d5_" + person,
                job_role="engineer",
                employment_start=(business_today() - timedelta(days=1)).isoformat(),
                employment_end=(business_today() + timedelta(days=59)).isoformat(),
                expected_version=1,
            ),
        )
        assert response.status_code == 200, response.text
    ok(
        await post(
            c,
            f"/{sid}/turns",
            dict(
                turn_key=str(uuid4()),
                expected_version=0,
                content="为同名办理入职，明天到岗，权限到明年底",
            ),
            "hr",
        )
    )
    value = ok(await c["client"].get(BASE + f"/{sid}/onboarding-options", headers=auth("hr")))
    assert value["suggested_person_ids"] == []
    assert (
        value["interpretation"]["proposed"]["start_date"]
        == (business_today() + timedelta(days=1)).isoformat()
    )
    assert all(p["requested_changes"] for p in value["people"])
    invalid = await post(
        c,
        f"/{sid}/proposals",
        dict(
            proposal_key=str(uuid4()),
            expected_version=1,
            request={
                **body(),
                "facts": {"start_date": (business_today() + timedelta(days=1)).isoformat()},
            },
        ),
        "hr",
    )
    assert invalid.status_code == 409 and "requires_hr_confirmation" in invalid.text
    for actor in ["finance", "lead", "peer", "other"]:
        assert (
            await c["client"].get(BASE + f"/{sid}/onboarding-options", headers=auth(actor))
        ).status_code in {403, 404}


async def test_batch_different_creation_keys_conflict_concurrently(procurement):
    c = procurement
    await setup(c)
    before = c["store"].snapshot(c["tenant"])
    sid = await new(c, "onboarding", "hr")
    body = dict(expected_version=0, person_ids=["emp", "peer"], item_ids=["design-seat"])
    responses = await asyncio.gather(
        *[post(c, f"/{sid}/onboarding-batch", body, "hr", str(uuid4())) for _ in range(2)]
    )
    assert sorted(r.status_code for r in responses) == [200, 409]
    assert "assistant_batch_already_created" in next(
        r.text for r in responses if r.status_code == 409
    )
    batch = ok(next(r for r in responses if r.status_code == 200))
    async with c["service"].connection() as conn:
        counts = await (
            await conn.execute(
                "SELECT count(*) AS batches, "
                "(SELECT count(*) FROM assistant_onboarding_batch_members WHERE batch_id=%s) "
                "AS members FROM assistant_onboarding_batches WHERE session_id=%s",
                (batch["id"], sid),
            )
        ).fetchone()
    assert counts == {"batches": 1, "members": 2}
    assert len({m["session_id"] for m in batch["members"]}) == 2 and batch["demand"]
    assert c["store"].snapshot(c["tenant"]) == before


async def test_batch_atomic_replay_aggregate_amount_and_partial_progress(procurement):
    c = procurement
    await setup(c)
    sid = await new(c, "onboarding", "hr")
    b = dict(expected_version=0, person_ids=["emp", "peer"], item_ids=["design-seat"])
    key = str(uuid4())
    results = await asyncio.gather(
        *[post(c, f"/{sid}/onboarding-batch", b, "hr", key) for _ in range(2)]
    )
    batch = ok(results[0])
    assert ok(results[1]) == batch
    conflict = await post(c, f"/{sid}/onboarding-batch", b, "hr", str(uuid4()))
    assert conflict.status_code == 409
    demand_sid = batch["demand"]["session_id"]
    q = ok(await quote(c, "design-seat", 2, "hr"))
    purchase = dict(
        business_type="procurement",
        text="两人设计工具整单",
        purpose="入职设计工具",
        onboarding_person_ids=["emp", "peer"],
        lines=[dict(item_id="design-seat", quantity=2, quote=q["quote"])],
        expected_total_cents=q["total_cents"],
    )
    forged = await post(
        c,
        f"/{demand_sid}/proposals",
        dict(
            proposal_key=str(uuid4()),
            expected_version=0,
            request={**purchase, "onboarding_person_ids": ["emp"]},
        ),
        "hr",
    )
    assert forged.status_code == 409
    p = await plan(c, demand_sid, purchase, who="hr")
    assert (
        p["preview"]["manifest"]["total_cents"] == 519800
        and p["preview"]["manifest"]["high_amount"]
    )
    demand = await commit(c, demand_sid, p)
    baseline = c["store"].snapshot(c["tenant"])
    assert (
        await decide(c, demand["id"], demand["plan_hash"], "procurement", "lead")
    ).status_code == 200
    assert await drive(c, demand["id"]) == "awaiting_approval"
    assert c["store"].snapshot(c["tenant"]) == baseline
    assert (
        await decide(c, demand["id"], demand["plan_hash"], "finance", "finance")
    ).status_code == 200
    assert await drive(c, demand["id"]) == "blocked"
    assert (await detail(c, demand["id"], "finance"))["procurement_result"][
        "status"
    ] == "purchased_unassigned"
    paid = c["store"].snapshot(c["tenant"])
    assert paid["balance_cents"] == baseline["balance_cents"] - 519800
    child = batch["members"][0]
    bypass = await post(
        c,
        f"/{child['session_id']}/proposals",
        dict(proposal_key=str(uuid4()), expected_version=0, request=body(child["person_id"])),
        "hr",
    )
    assert bypass.status_code == 409 and "aggregate_demand" in bypass.text
    low = ok(await quote(c, "ci-seat", 1, "hr"))
    split = await post(
        c,
        f"/{child['session_id']}/proposals",
        dict(
            proposal_key=str(uuid4()),
            expected_version=0,
            request=body(
                child["person_id"],
                dict(
                    purpose="不得拆单",
                    expected_total_cents=low["total_cents"],
                    lines=[dict(item_id="ci-seat", quantity=1, quote=low["quote"])],
                ),
            ),
        ),
        "hr",
    )
    assert split.status_code == 409 and "aggregate_demand" in split.text
    replacement = await post(
        c,
        f"/{child['session_id']}/proposals",
        dict(
            proposal_key=str(uuid4()),
            expected_version=0,
            request=body(child["person_id"], {"demand_request_id": str(uuid4())}),
        ),
        "hr",
    )
    assert replacement.status_code == 409 and "aggregate_demand" in replacement.text
    for i, member in enumerate(batch["members"]):
        p = await plan(
            c,
            member["session_id"],
            body(member["person_id"], {"demand_request_id": demand["id"]}),
            who="hr",
        )
        row = await commit(c, member["session_id"], p)
        assert (
            await decide(c, row["id"], row["plan_hash"], "foundation", "lead")
        ).status_code == 200
        # Source demand already carries independent finance; original member gates remain.
        for _ in range(4):
            status = await drive(c, row["id"])
            if status == "succeeded":
                break
            current = await detail(c, row["id"], "finance")
            actor = "finance" if current["current_gate"] == "finance" else "lead"
            assert (
                await decide(c, row["id"], row["plan_hash"], current["current_gate"], actor)
            ).status_code == 200
        assert status == "succeeded"
        deliveries = (await detail(c, row["id"], "hr"))["procurement_result"]["deliveries"]
        assert {d["person_id"] for d in deliveries} == {member["person_id"]}
        progress = ok(await c["client"].get(BASE + f"/{sid}/onboarding-batch", headers=auth("hr")))
        assert sum(bool(m["requests"]) for m in progress["members"]) == i + 1
    final = c["store"].snapshot(c["tenant"])
    assert final["orders"] == paid["orders"] and final["balance_cents"] == paid["balance_cents"]
    assert len(final["seats"]) == 2
