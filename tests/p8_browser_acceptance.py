"""Fresh browser evidence for return/correction and mobile P8 flows."""

import asyncio
import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from tests.p7_browser_acceptance import ProcurementApplication
from tests.test_asset_inventory_integration import assets  # noqa: F401
from tests.test_p0_p1_http_closure import auth, closed, opa_server  # noqa: F401
from tests.test_p7_procurement_integration import procurement  # noqa: F401

pytestmark = pytest.mark.integration


async def test_real_page_partial_procurement_correction_retains_paid_seat(procurement):  # noqa: F811
    from tests.test_p7_procurement_integration import ledger

    c = procurement
    live = ProcurementApplication(c)
    purpose = "部分交付后补充原许可使用人"
    revised_purpose = "保留首项席位，只交付剩余原许可"
    try:
        await live.start()
        original = (
            await live.browser(
                "submit",
                actor="hr",
                purpose=purpose,
                lines=[
                    dict(item_id="ci-seat", quantity=1, assignee_ids=["emp"]),
                    dict(item_id="sandbox-seat", quantity=2, assignee_ids=[]),
                ],
            )
        )["submission"]
        live.request_ids.append(original["id"])
        await live.browser("approve", "lead", original["id"], purpose=purpose)
        await live.until(original["id"], "awaiting_approval", "finance", actor="hr")
        assert not c["store"].snapshot(c["tenant"])["orders"]
        await live.browser("approve", "finance", original["id"], purpose=purpose)
        stopped = await live.until(original["id"], "blocked", actor="hr")
        before = c["store"].snapshot(c["tenant"])
        assert len(before["orders"]) == 2 and len(before["seats"]) == 1
        assert stopped["procurement_result"]["status"] == "partially_delivered"
        returned = await live.browser(
            "return_correction", "finance", original["id"], purpose=purpose
        )
        revised = (
            await live.browser(
                "correct_remaining",
                "hr",
                original["id"],
                purpose=purpose,
                newPurpose=revised_purpose,
                assigneeIds=["emp", "peer"],
                mobile=True,
            )
        )["submission"]
        live.request_ids.append(revised["id"])
        assert revised["total_cents"] == 0
        assert [g["gate_id"] for g in revised["gates"]] == ["procurement", "finance"]
        assert all(g["decision"] is None for g in revised["gates"])
        assert c["store"].snapshot(c["tenant"]) == before
        await live.browser("approve", "lead", revised["id"], purpose=revised_purpose)
        await live.until(revised["id"], "awaiting_approval", "finance", actor="hr")
        assert c["store"].snapshot(c["tenant"]) == before
        live.stop(live.worker)
        live.stop(live.api)
        await live.start_api("api-restarted")
        live.start_worker("worker-restarted")
        await live.browser("approve", "finance", revised["id"], purpose=revised_purpose)
        final = await live.until(revised["id"], "succeeded", actor="hr")
        await live.browser(
            "observe", "hr", revised["id"], purpose=revised_purpose, status="delivered", mobile=True
        )
        after = c["store"].snapshot(c["tenant"])
        assert after["orders"] == before["orders"]
        assert after["balance_cents"] == before["balance_cents"] == 8994700
        assert len(after["seats"]) == 3 and not after["refunds"]
        assert all(after["seats"][key] == value for key, value in before["seats"].items())
        assert final["procurement_result"]["delivered_seats"] == 3
        assert len(final["execution"]["steps"]) == 2
        assert final["execution"]["steps"][0]["operation"] == "money.bind_seat"
        account = await ledger(c)
        assert account["journal_total_cents"] == after["balance_cents"]
        assert len([e for e in account["items"] if e["entry_type"] == "purchase"]) == 2
        live.report(
            dict(
                result="passed",
                original=stopped,
                correction=returned["correction"],
                final=final,
                ledger=account,
                retained_seats=before["seats"],
            )
        )
    finally:
        await live.close()


async def test_real_page_scope_revocation_ignores_previously_authorized_response(closed):  # noqa: F811
    from tests.p6_browser_acceptance import PersonnelApplication
    from tests.test_p6_personnel_integration import intake

    c = closed
    original = await intake(c)
    directory = (await c["client"].get("/v1/memory/organization", headers=auth("admin"))).json()
    saved = await c["client"].put(
        "/v1/memory/organization",
        headers=auth("admin"),
        json=dict(
            expected_version=directory["version"],
            departments=[
                {**d, "parent_id": "back"} if d["id"] == "front" else d
                for d in directory["departments"]
            ],
            members=[
                {**m, "department_id": "back"} if m["id"] == "hr" else m
                for m in directory["members"]
            ],
            systems=directory["systems"],
        ),
    )
    assert saved.status_code == 200, saved.text
    c["holder"][0] = c["holder"][0].model_copy(
        update={
            "auth_credentials": [
                item.model_copy(update={"department_id": "back", "managed_departments": []})
                if item.user_id == "hr"
                else item
                for item in c["holder"][0].auth_credentials
            ]
        }
    )

    class DelayedApplication(PersonnelApplication):
        def spawn(self, label, code):
            if label == "api":
                code = (
                    "import asyncio,sys; from tests.p8_response_barrier import serve; "
                    "factory=asyncio.SelectorEventLoop if sys.platform=='win32' "
                    "else asyncio.new_event_loop; runner=asyncio.Runner(loop_factory=factory); "
                    f"runner.run(serve({self.port},{str(self.output)!r}))"
                )
            return super().spawn(label, code)

    live = DelayedApplication(c, "p8-scope-late-response")
    task = None
    path = "/v1/personnel/requests/" + original["id"]
    (live.output / "target-path").write_text(path, encoding="utf-8")

    async def wait_file(name):
        async with asyncio.timeout(45):
            while not (live.output / name).exists():
                if task and task.done():
                    await task
                await asyncio.sleep(0.1)

    try:
        await live.start_api()
        live.start_worker()
        before = c["store"].snapshot(c["tenant"])
        task = asyncio.create_task(
            live.page(
                "scope_late",
                "hr",
                armedFile=str(live.output / "armed"),
                clearedFile=str(live.output / "cleared"),
                sentFile=str(live.output / "sent.json"),
            )
        )
        await wait_file("captured.json")
        captured = json.loads((live.output / "captured.json").read_text(encoding="utf-8"))
        assert captured["status"] == 200
        current = (await live.client.get("/v1/memory/organization", headers=auth("admin"))).json()
        revoked = await live.client.put(
            "/v1/memory/organization",
            headers=auth("admin"),
            json=dict(
                expected_version=current["version"],
                departments=[
                    {**d, "parent_id": None} if d["id"] == "front" else d
                    for d in current["departments"]
                ],
                members=current["members"],
                systems=current["systems"],
            ),
        )
        assert revoked.status_code == 200, revoked.text
        denied = await live.client.get(path, headers=auth("hr"))
        assert denied.status_code == 403, denied.text
        identity = await live.client.get("/v1/approval-requests/identity", headers=auth("hr"))
        assert identity.status_code == 200, identity.text
        await wait_file("cleared")
        (live.output / "release").write_text("send-original-bytes", encoding="utf-8")
        report = await task
        sent = json.loads((live.output / "sent.json").read_text(encoding="utf-8"))
        assert sent == captured and report["scopeClearedAfterLateResponse"]
        assert c["store"].snapshot(c["tenant"]) == before
        live.report(
            dict(
                result="passed",
                request_id=original["id"],
                delayed_response=captured,
                sent_response=sent,
                page=report,
                effects_unchanged=True,
            )
        )
    finally:
        (live.output / "release").write_text("release-on-cleanup", encoding="utf-8")
        if task and not task.done():
            await task
        await live.close()


async def test_real_page_refund_correction_reapproves_original_payment(procurement):  # noqa: F811
    from tests.test_p7_procurement_integration import ledger

    c = procurement
    live = ProcurementApplication(c)
    purpose = "P8退款补正原付款"
    try:
        await live.start()
        payment = (
            await live.browser(
                "submit", purpose=purpose, lines=[{"item_id": "ci-seat", "quantity": 2}]
            )
        )["submission"]
        live.request_ids.append(payment["id"])
        await live.browser("approve", "lead", payment["id"], purpose=purpose)
        await live.until(payment["id"], "blocked")
        refund = (
            await live.browser(
                "refund",
                "emp",
                payment["id"],
                purpose=purpose,
                amount=11000,
                refundReason="P8原退款理由",
            )
        )["submission"]
        live.request_ids.append(refund["id"])
        await live.browser(
            "return_correction",
            "lead",
            refund["id"],
            purpose="P8原退款理由",
            correctionReason="补合同未开通说明",
            correctionFields="reason",
        )
        before = c["store"].snapshot(c["tenant"])
        corrected = (
            await live.browser(
                "correct_refund",
                "emp",
                refund["id"],
                purpose="P8原退款理由",
                paymentId=payment["id"],
                amount=11000,
                refundReason="P8已核对未开通合同退款",
            )
        )["submission"]
        live.request_ids.append(corrected["id"])
        assert corrected["id"] != refund["id"]
        assert c["store"].snapshot(c["tenant"]) == before
        await live.browser("approve", "lead", corrected["id"], purpose="P8已核对未开通合同退款")
        await live.until(corrected["id"], "awaiting_approval", gate="finance")
        assert c["store"].snapshot(c["tenant"]) == before
        await live.browser("approve", "finance", corrected["id"], purpose="P8已核对未开通合同退款")
        final = await live.until(corrected["id"], "succeeded")
        state = c["store"].snapshot(c["tenant"])
        assert len(state["refunds"]) == len(state["orders"]) == 1 and not state["seats"]
        assert state["balance_cents"] == 10000000
        journal = await ledger(c)
        assert len([e for e in journal["items"] if e["entry_type"] == "refund"]) == 1
        assert final["corrections"][0]["source_id"] == refund["id"]
        live.report(
            dict(
                result="passed",
                payment=payment,
                original_refund=refund,
                corrected=corrected,
                final=final,
                journal=journal,
            )
        )
    finally:
        await live.close()


async def test_real_page_directory_revocation_clears_visible_session(closed):  # noqa: F811
    from tests.p5_browser_acceptance import LiveApplication
    from tests.test_p5_onboarding_integration import p5_body

    c = closed
    await p5_body(c)
    live = LiveApplication(c, "p8-live-revocation")
    page_task = None
    try:
        await live.start_api()
        live.start_worker()
        row = (await live.browser("submit", mode="form"))["submission"]
        live.request_ids.append(row["id"])
        before = c["store"].snapshot(c["tenant"])
        ready, revoked = live.output / "ready", live.output / "revoked"
        page_task = asyncio.create_task(
            live.browser(
                "revoked_session",
                request_id=row["id"],
                readyFile=str(ready),
                revokedFile=str(revoked),
            )
        )
        for _ in range(300):
            if ready.exists():
                break
            if page_task.done():
                await page_task
            await asyncio.sleep(0.1)
        assert ready.exists(), live.output
        response = await live.client.get("/v1/memory/organization", headers=auth("admin"))
        assert response.status_code == 200, response.text
        directory = response.json()
        response = await live.client.put(
            "/v1/memory/organization",
            headers=auth("admin"),
            json={
                "expected_version": directory["version"],
                "departments": directory["departments"],
                "systems": directory["systems"],
                "members": [
                    {**member, "active": False} if member["id"] == "emp" else member
                    for member in directory["members"]
                ],
            },
        )
        assert response.status_code == 200, response.text
        revoked.write_text("revoked", encoding="utf-8")
        report = await page_task
        assert report["sessionCleared"]
        assert c["store"].snapshot(c["tenant"]) == before
        live.report(
            dict(result="passed", request_id=row["id"], page=report, effects_unchanged=True)
        )
    finally:
        if page_task and not page_task.done():
            await page_task
        await live.close()


async def test_real_page_return_correction_and_fresh_approval(procurement):  # noqa: F811
    c = procurement
    live = ProcurementApplication(c)
    purpose = "P8页面退回原用途"
    try:
        await live.start()
        initial = (
            await live.browser(
                "submit",
                purpose=purpose,
                narrative=True,
                lines=[{"item_id": "ci-seat", "quantity": 1, "assignee_ids": ["emp"]}],
            )
        )["submission"]
        live.request_ids.append(initial["id"])
        before = c["store"].snapshot(c["tenant"])
        returned = await live.browser("return_correction", "lead", initial["id"], purpose=purpose)
        await live.until(initial["id"], "cancelled")
        assert c["store"].snapshot(c["tenant"]) == before
        revised = (
            await live.browser(
                "correct",
                "emp",
                initial["id"],
                purpose=purpose,
                newPurpose="P8页面补正研发构建用途",
                mobile=True,
            )
        )["submission"]
        live.request_ids.append(revised["id"])
        assert revised["id"] != initial["id"]
        assert revised["status"] == "awaiting_approval"
        assert all(g["decision"] is None for g in revised["gates"])
        assert c["store"].snapshot(c["tenant"]) == before
        await live.browser("approve", "lead", revised["id"], purpose="P8页面补正研发构建用途")
        final = await live.until(revised["id"], "succeeded")
        await live.browser(
            "observe",
            "emp",
            revised["id"],
            purpose="P8页面补正研发构建用途",
            mobile=True,
            status="delivered",
        )
        state = c["store"].snapshot(c["tenant"])
        assert len(state["orders"]) == len(state["seats"]) == 1
        assert state["balance_cents"] == before["balance_cents"] - 5500
        assert final["corrections"][0]["source_id"] == initial["id"]
        live.report(
            {
                "correction": returned["correction"],
                "initial": initial,
                "revised": revised,
                "final": final,
                "balance_cents": state["balance_cents"],
            }
        )
    finally:
        await live.close()


@pytest.mark.parametrize("action,status", [("cancel", "cancelled"), ("reject", "rejected")])
async def test_real_page_offline_relogin_and_reasoned_stop(closed, action, status):  # noqa: F811
    from tests.p5_browser_acceptance import LiveApplication
    from tests.test_p5_onboarding_integration import p5_body

    c = closed
    await p5_body(c)
    live = LiveApplication(c, "p8-" + action)
    try:
        await live.start_api()
        live.start_worker()
        original = (await live.browser("submit", mode="form"))["submission"]
        live.request_ids.append(original["id"])
        before = c["store"].snapshot(c["tenant"])
        network = await live.browser("offline_resume", "emp", original["id"])
        assert network["beforeRefresh"]["status"] == network["afterRelogin"]["status"]
        stopped = await live.browser(
            action, "emp" if action == "cancel" else "lead", original["id"]
        )
        final = await live.until(original["id"], status)
        assert final["plan_hash"] == original["plan_hash"]
        assert c["store"].snapshot(c["tenant"]) == before
        live.report(
            dict(result="passed", action=action, final=final, page=stopped, network=network)
        )
    finally:
        await live.close()


async def test_real_page_security_manual_resolution_preserves_failed_journal(closed):  # noqa: F811
    from apps.mockcorp.models import MockSettings
    from apps.mockcorp.service import MockCorp

    from tests.p5_browser_acceptance import LiveApplication
    from tests.test_p5_onboarding_integration import prepare_person, prepare_template

    c = closed
    await prepare_template(c)
    await prepare_person(c, "emp", username="p8_manual_case")
    live = ProcurementApplication(c)

    async def page(action, actor="emp", request_id=None, **kwargs):
        return await LiveApplication.browser(live, action, actor, request_id, **kwargs)

    try:
        await live.start()
        original = (await page("submit", mode="form"))["submission"]
        live.request_ids.append(original["id"])
        # Synthetic external business conflict, through the real supplier transaction.
        supplier = MockCorp(c["store"], MockSettings(_env_file=None, code_seat_limit=1000))
        user = supplier.execute(
            c["tenant"],
            "identity.create_user",
            {"username": "existing_manual_user", "display_name": "Existing owner"},
            key="p8-manual-external-user",
            actor="seed:isolated-test",
        )
        assert user.status == 201
        mailbox = supplier.execute(
            c["tenant"],
            "identity.create_mailbox",
            {"user_id": user.body["result"]["id"], "email": "p8_manual_case@example.com"},
            key="p8-manual-external-mail",
            actor="seed:isolated-test",
        )
        assert mailbox.status == 201
        await page("approve", "lead", original["id"])
        failed = await live.until(original["id"], "blocked")
        before = c["store"].snapshot(c["tenant"])
        resolved = await page("manual_resolve", "security", original["id"])
        assert resolved["resolution"]["status"] == "closed"
        assert resolved["resolution"]["resolution"]["actor"] == "security"
        final = await live.until(original["id"], "blocked")
        assert final["execution"] == failed["execution"]
        assert c["store"].snapshot(c["tenant"]) == before
        live.report(
            dict(
                result="passed",
                original=original["id"],
                resolution=resolved,
                journal_preserved=True,
            )
        )
    finally:
        await live.close()


async def test_real_page_partial_onboarding_correction_keeps_original_identity(closed):  # noqa: F811
    from tests.p5_browser_acceptance import LiveApplication
    from tests.test_p5_onboarding_integration import prepare_person, prepare_template

    c = closed
    await prepare_template(c, permission="write")
    await prepare_person(c, "emp", username="p8_partial_page")
    live = LiveApplication(c, "p8-partial-onboarding-correction")
    async with c["service"].connection() as conn:
        seed_keys = {
            r["key"]
            for r in await (
                await conn.execute(
                    "SELECT key FROM mockcorp_receipts WHERE tenant=%s", (c["tenant"],)
                )
            ).fetchall()
        }
    try:
        await live.start_api()
        live.start_worker()
        parent = (await live.browser("submit", mode="form"))["submission"]
        live.request_ids.append(parent["id"])
        await live.browser("approve", "lead", parent["id"])
        prior = await live.until(parent["id"], "awaiting_approval", "access")
        before = c["store"].snapshot(c["tenant"])
        assert len(before["users"]) == len(before["mailboxes"]) == len(before["tickets"]) == 1
        returned = await live.browser("return_correction", "security", parent["id"])
        child = (await live.browser("correct", "emp", parent["id"], mode="form"))["submission"]
        live.request_ids.append(child["id"])
        assert child["id"] != parent["id"]
        assert [s["id"] for s in child["snapshot"]["plan"]["steps"]] == ["p1_invite"]
        assert all(not g["decision"] for g in child["gates"])
        assert c["store"].snapshot(c["tenant"]) == before
        await live.browser("approve", "lead", child["id"])
        await live.until(child["id"], "awaiting_approval", "access")
        assert c["store"].snapshot(c["tenant"]) == before
        live.stop(live.worker)
        live.stop(live.api)
        await live.start_api("api-restarted")
        live.start_worker("worker-restarted")
        await live.browser("observe", "emp", child["id"], bodyText="原账号和邮箱不重复创建")
        await live.browser("approve", "security", child["id"])
        final = await live.until(child["id"], "succeeded")
        observed = await live.browser(
            "observe",
            "emp",
            child["id"],
            statusText="已完成",
            mobile=True,
            businessChanges=["权限", "不存在", "读写", "原收据已确认", "已发生"],
        )
        assert "读写" in observed["beforeRefresh"]["text"]
        after = c["store"].snapshot(c["tenant"])
        for collection in (
            "users",
            "mailboxes",
            "tickets",
            "orders",
            "seats",
            "refunds",
            "balance_cents",
        ):
            assert after[collection] == before[collection]
        assert len(after["members"]) == 1
        assert len(final["execution"]["steps"]) == 1
        keys = [s["key"] for s in prior["execution"]["steps"] if s["status"] == "succeeded"]
        keys += [s["key"] for s in final["execution"]["steps"]]
        async with c["service"].connection() as conn:
            receipts = await (
                await conn.execute(
                    "SELECT key FROM mockcorp_receipts WHERE tenant=%s ORDER BY key", (c["tenant"],)
                )
            ).fetchall()
        assert {r["key"] for r in receipts} == seed_keys | set(keys)
        assert len(keys) == len(set(keys)) == 4
        live.report(
            dict(
                result="passed",
                original=parent["id"],
                correction=returned["correction"],
                final=final,
                receipts=keys,
                retained_collections_unchanged=True,
            )
        )
    finally:
        await live.close()


async def test_real_page_onboarding_return_and_new_confirmation(closed):  # noqa: F811
    from tests.p5_browser_acceptance import LiveApplication
    from tests.test_p5_onboarding_integration import p5_body

    c = closed
    await p5_body(c)
    live = LiveApplication(c, "p8-onboarding-correction")
    try:
        await live.start_api()
        live.start_worker()
        original = (await live.browser("submit", mode="form"))["submission"]
        live.request_ids.append(original["id"])
        before = c["store"].snapshot(c["tenant"])
        returned = await live.browser("return_correction", "lead", original["id"])
        revised = (await live.browser("correct", "emp", original["id"], mode="form"))["submission"]
        live.request_ids.append(revised["id"])
        assert original["id"] != revised["id"]
        assert revised["status"] == "awaiting_approval"
        assert all(not g["decision"] for g in revised["gates"])
        assert c["store"].snapshot(c["tenant"]) == before
        await live.browser("approve", "lead", revised["id"])
        final = await live.until(revised["id"], "succeeded")
        assert final["corrections"][0]["source_id"] == original["id"]
        assert len(final["execution"]["steps"]) == 4
        assert all(s["status"] == "succeeded" for s in final["execution"]["steps"])
        live.report(
            dict(
                result="passed",
                original=original["id"],
                correction=returned["correction"],
                final=final,
            )
        )
    finally:
        await live.close()


@pytest.mark.parametrize("mode", ["offboarding", "role_change"])
async def test_real_page_personnel_return_and_new_hr_confirmation(closed, mode):  # noqa: F811
    await personnel_correction_page(closed, mode)


async def test_real_page_offboarding_correction_through_receipts(assets):  # noqa: F811
    from tests.test_access_lifecycle_integration import fixture

    await fixture(assets)
    await personnel_correction_page(assets, "offboarding", execute=True)


@pytest.mark.parametrize("entry", ["personnel", "approval"])
async def test_real_page_partial_offboarding_correction_preserves_handover(
    assets,  # noqa: F811
    entry,
):
    from tests.p6_browser_acceptance import PersonnelApplication, prepare
    from tests.test_access_lifecycle_integration import fixture

    c = assets
    await fixture(c)
    live = PersonnelApplication(c, "p8-partial-offboarding-correction")
    effective = (datetime.now(ZoneInfo("Asia/Shanghai")) - timedelta(minutes=1)).strftime(
        "%Y-%m-%dT%H:%M"
    )
    try:
        await live.start_api()
        live.start_worker()
        pid, eid = await prepare(live)
        await live.browser("approve", "lead", eid)
        await live.until(eid, "awaiting_approval", "access", actor="finance")
        if entry == "personnel":
            await live.browser("reject", "security", eid)
            await live.until(eid, "rejected", actor="finance")
        else:
            returned = await live.browser("return_correction", "security", eid)
            await live.until(eid, "cancelled", actor="finance")
        parent = await live.personnel_until(
            pid, "partial_complete" if entry == "personnel" else "superseded"
        )
        assert len(parent["execution"]["effects"]) == 2
        before = c["store"].snapshot(c["tenant"])
        if entry == "personnel":
            returned = await live.page("return_correction", "hr")
        child = (await live.page("correct", effective=effective, mode="offboarding"))["submission"]
        assert child["id"] != pid and child["execution"] is None
        assert c["store"].snapshot(c["tenant"]) == before
        await live.page("confirm", "hr", effective=effective)
        await live.personnel_until(child["id"], "waiting_handover_review")
        await live.page("review", "lead")
        # The child starts at access because the original foundation effects are
        # retained. waiting_manager is only the creation transition; the worker
        # persists waiting_approval once it observes the actual access gate.
        planned = await live.personnel_until(child["id"], "waiting_approval")
        next_id = planned["execution"]["id"]
        live.request_ids.append(next_id)
        assert planned["execution"]["current_gate"] == "access"
        assert c["store"].snapshot(c["tenant"]) == before
        for actor, gate in (("security", "finance"), ("plain_finance", "identity")):
            await live.browser("approve", actor, next_id)
            await live.until(next_id, "awaiting_approval", gate, actor="finance")
        await live.browser("approve", "hr", next_id)
        await live.until(next_id, "succeeded", actor="finance")
        final = await live.personnel_until(child["id"], "partial_complete")
        await live.page("observe", "hr", expectedText="保留的原版本效果", refresh=True, mobile=True)
        assert len(final["execution"]["effects"]) == 3
        assert final["execution"]["retained_effects"] == parent["execution"]["effects"]
        assert final["corrections"][0]["source_id"] == (pid if entry == "personnel" else eid)
        state = c["store"].snapshot(c["tenant"])
        assert state["balance_cents"] == before["balance_cents"]
        assert state["orders"] == before["orders"] and state["refunds"] == before["refunds"]
        assert not state["users"][c["asset_ids"]["users"][1]]["active"]
        assert c["asset_ids"]["members"][1] not in state["members"]
        assert not state["seats"][c["asset_ids"]["seats"][1]]["active"]
        live.report(
            dict(
                result="passed",
                parent=parent,
                correction=returned["correction"],
                child=child,
                final=final,
                retained_receipts=2,
                new_receipts=3,
            )
        )
    finally:
        await live.close()


async def test_real_page_transfer_correction_through_receipts(closed):  # noqa: F811
    from tests.test_p6_dual_scope_integration import setup_transfer

    await setup_transfer(closed, start=False)
    await personnel_correction_page(closed, "role_change", execute=True)


async def personnel_correction_page(c, mode, *, execute=False):
    from tests.p6_browser_acceptance import PersonnelApplication

    live = PersonnelApplication(c, "p8-" + mode + "-correction" + ("-executed" if execute else ""))
    effective = (datetime.now(ZoneInfo("Asia/Shanghai")) - timedelta(minutes=1)).strftime(
        "%Y-%m-%dT%H:%M"
    )
    try:
        await live.start_api()
        live.start_worker()
        submitted = await live.page("submit", effective=effective, mode=mode, narrative=True)
        original = submitted["submission"]
        assert submitted["narrative"]["business_type"] == mode
        assert original["mode"] == mode and original["target_person_id"] == "emp"
        before = c["store"].snapshot(c["tenant"])
        returned = await live.page("return_correction", "hr")
        revised = (await live.page("correct", effective=effective, mode=mode))["submission"]
        assert revised["id"] != original["id"]
        assert revised["mode"] == mode and revised["status"] == "waiting_hr"
        assert revised["execution"] is None
        assert revised["corrections"][0]["source_id"] == original["id"]
        assert c["store"].snapshot(c["tenant"]) == before
        final = None
        receipts = []
        if execute:
            await live.page("confirm", "hr", effective=effective)
            await live.personnel_until(revised["id"], "waiting_receivers")
            if mode == "role_change":
                await live.page("assign", "hr", recipientCount=1, receiver="lead-ticket")
                await live.page("accept", "lead", recipientCount=1)
                await live.page("department", "lead", side="source")
                await live.page("department", "other", side="destination")
            else:
                await live.page("assign", "hr")
                await live.page("accept", "peer")
            await live.page("review", "lead")
            ready = await live.personnel_until(revised["id"], "waiting_manager")
            execution_id = ready["execution"]["id"]
            live.request_ids.append(execution_id)
            assert c["store"].snapshot(c["tenant"]) == before
            await live.browser("approve", "lead", execution_id)
            await live.until(execution_id, "awaiting_approval", "access", actor="finance")
            await live.browser("approve", "security", execution_id)
            if mode == "role_change":
                await live.until(execution_id, "awaiting_approval", "new_access", actor="finance")
                await live.browser(
                    "approve",
                    "back_emp",
                    execution_id,
                    gateText="目标部门新增权限确认",
                    bodyText="转岗调权",
                )
            else:
                await live.until(execution_id, "awaiting_approval", "finance", actor="finance")
                await live.browser("approve", "plain_finance", execution_id)
                await live.until(execution_id, "awaiting_approval", "identity", actor="finance")
                await live.browser("approve", "hr", execution_id)
            await live.until(execution_id, "succeeded", actor="finance")
            final = await live.personnel_until(
                revised["id"], "completed" if mode == "role_change" else "partial_complete"
            )
            await live.page(
                "observe",
                "other" if mode == "role_change" else "hr",
                expectedText="办理完成" if mode == "role_change" else "部分完成",
                refresh=True,
                mobile=True,
            )
            old = await live.client.get(
                "/v1/personnel/requests/" + original["id"], headers=auth("hr")
            )
            assert old.status_code == 200, old.text
            assert old.json()["status"] == "superseded" and old.json()["execution"] is None
            assert final["corrections"][0]["result_id"] == revised["id"]
            async with c["service"].connection() as conn:
                receipts = await (
                    await conn.execute(
                        "SELECT receipt_key,operation FROM mockcorp_asset_effects "
                        "WHERE request_id=%s ORDER BY created_at,receipt_key",
                        (execution_id,),
                    )
                ).fetchall()
                directory = await (
                    await conn.execute(
                        "SELECT department_id FROM org_members WHERE tenant=%s AND id='emp'",
                        (c["tenant"],),
                    )
                ).fetchone()
            assert len(receipts) == (3 if mode == "role_change" else 5)
            assert len({r["receipt_key"] for r in receipts}) == len(receipts)
            state = c["store"].snapshot(c["tenant"])
            assert state["balance_cents"] == before["balance_cents"]
            assert state["orders"] == before["orders"] and state["refunds"] == before["refunds"]
            if mode == "role_change":
                assert directory["department_id"] == "back"
                assert len([r for r in receipts if r["operation"] == "code.grant_member"]) == 1
            else:
                assert not state["users"][c["asset_ids"]["users"][1]]["active"]
                assert c["asset_ids"]["members"][1] not in state["members"]
                assert not state["seats"][c["asset_ids"]["seats"][1]]["active"]
                assert (
                    state["tickets"][c["asset_ids"]["tickets"][1]]["assignee_id"]
                    == c["asset_ids"]["users"][2]
                )
        live.report(
            dict(
                result="passed",
                original=original,
                correction=returned["correction"],
                revised=revised,
                effects_unchanged_before_fresh_approval=True,
                final=final,
                receipts=receipts,
            )
        )
    finally:
        await live.close()
