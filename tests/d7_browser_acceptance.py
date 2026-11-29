"""D7 real Edge, isolated PostgreSQL/OPA/API/worker/MockCorp; no model substitutes."""

import asyncio
import json
import shutil
import subprocess

import pytest

from tests.p5_browser_acceptance import ROOT
from tests.p7_browser_acceptance import ProcurementApplication
from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p7_procurement_integration import procurement, submit

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration


async def browser(live, **config):
    output = live.output / config.get("phase", "pages")
    runtime = live.output / "browser-runtime"
    runtime.mkdir(exist_ok=True)
    result = await asyncio.to_thread(
        subprocess.run,
        [shutil.which("node"), str(ROOT / "scripts/d7_browser_acceptance.mjs")],
        cwd=ROOT,
        env={
            **live.env,
            "CASEFLOW_D7_BROWSER": json.dumps(dict(baseUrl=live.url, output=str(output), **config)),
            "TMP": str(runtime),
            "TEMP": str(runtime),
        },
        capture_output=True,
        encoding="utf-8",
        timeout=300,
    )
    (live.output / (config.get("phase", "pages") + ".stdout.log")).write_text(
        result.stdout, encoding="utf-8"
    )
    (live.output / (config.get("phase", "pages") + ".stderr.log")).write_text(
        result.stderr, encoding="utf-8"
    )
    assert result.returncode == 0, result.stderr + "\n" + str(output)
    return json.loads((output / "network-and-result.json").read_text(encoding="utf-8"))


async def test_d7_before_pages(procurement):
    c = procurement
    response = await submit(c, [("ci-seat", 3)], expected=16500, assignee_ids=["emp"])
    assert response.status_code == 200, response.text
    live = ProcurementApplication(c)
    try:
        await live.start()
        report = await browser(live, phase="before", requestId=response.json()["id"])
        live.report(report)
    finally:
        await live.close()


async def test_d7_five_roles_after_pages(procurement):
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
                            "inventory.finance",
                            "procurement.approve_high_amount",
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
    rows = {}
    for actor in ("emp", "hr", "security", "plain_finance"):
        response = await submit(c, [("ci-seat", 3)], who=actor, expected=16500)
        assert response.status_code == 200, response.text
        rows[actor] = response.json()["id"]
    rows["lead"] = rows["finance"] = rows["emp"]
    # Composite leader has actual directory qualification and a finance capability.
    directory = (await c["client"].get("/v1/memory/organization", headers=auth("admin"))).json()
    result = await c["client"].put(
        "/v1/memory/organization",
        headers=auth("admin"),
        json=dict(
            expected_version=directory["version"],
            departments=directory["departments"],
            members=directory["members"],
            systems=directory["systems"],
        ),
    )
    assert result.status_code == 200, result.text
    live = ProcurementApplication(c)
    try:
        await live.start()
        report = await browser(live, phase="after", requestIds=rows)
        assert report["result"] == "passed"
        live.report(report)
    finally:
        await live.close()


async def test_d7_keyboard_form_people_and_approval(procurement):
    c = procurement
    live = ProcurementApplication(c)
    try:
        await live.start()
        report = await browser(live, phase="keyboard", action="keyboard")
        assert report["keyboardOnlyControls"]
        final = await live.until(report["submission"]["id"], "succeeded")
        assert final["business"]["delivery"]["delivered_seats"] == 1
        assert final["business"]["payments"]["confirmed_paid_cents"] == 5500
        live.report(dict(page=report, final=final))
    finally:
        await live.close()


@pytest.mark.parametrize("large", [False, True])
async def test_d7_real_plan_small_large_and_mobile_equivalent(procurement, large):
    from tests.test_p7_procurement_integration import catalog, detail, new_key, quote

    c = procurement
    items = await catalog(c, "hr")
    lines = [(key, 2) for key in items] if large else [("ci-seat", 1)]
    total = sum(items[key]["unit_price_cents"] * quantity for key, quantity in lines)
    quotes = []
    for item, quantity in lines:
        q = await quote(c, item, quantity, "hr")
        assert q.status_code == 200, q.text
        quotes.append(dict(item_id=item, quantity=quantity, quote=q.json()["quote"]))
    response = await c["client"].post(
        "/v1/procurement/requests",
        headers={**auth("hr"), "Idempotency-Key": new_key()},
        json=dict(
            lines=quotes,
            purpose="D7真实依赖图验收",
            text="隔离环境核对原计划依赖",
            expected_total_cents=total,
            assignee_ids=["emp", "peer"] if large else ["emp"],
            exception_reason="隔离验收五种商品的原计划完整依赖，未批准前不执行",
        ),
    )
    assert response.status_code == 200, response.text
    before = await detail(c, response.json()["id"], "hr")
    steps = before["snapshot"]["plan"]["steps"]
    assert len(steps) > 12 if large else len(steps) == 2
    live = ProcurementApplication(c)
    try:
        await live.start()
        report = await browser(
            live,
            phase="large-dag" if large else "small-dag",
            action="dag",
            requestId=before["id"],
            steps=steps,
            planHash=before["plan_hash"],
        )
        assert report["result"] == "passed"
        assert report["after"]["snapshot"]["plan"] == before["snapshot"]["plan"]
        assert report["after"]["gates"] == before["gates"]
        assert not c["store"].snapshot(c["tenant"])["orders"]
        live.report(report)
    finally:
        await live.close()


async def test_d7_native_browser_zoom_200percent(procurement):
    c = procurement
    row = await submit(c, [("ci-seat", 3)], expected=16500, assignee_ids=["emp"])
    assert row.status_code == 200, row.text
    live = ProcurementApplication(c)
    try:
        await live.start()
        report = await browser(live, phase="native-zoom", action="zoom", requestId=row.json()["id"])
        assert report["result"] == "passed"
        final = await live.until(row.json()["id"], "blocked")
        assert final["business"]["payments"]["confirmed_paid_cents"] == 16500
        assert final["business"]["delivery"]["delivered_seats"] == 1
        live.report(dict(page=report, final=final))
    finally:
        await live.close()


async def test_d7_unavailable_supplier_balance_is_unknown_not_reconciled_zero(procurement):
    live = ProcurementApplication(procurement)
    try:
        await live.start()
        live.stop(live.supplier)  # Explicit transport failure injection; no synthetic response.
        report = await browser(live, phase="unknown-balance", action="unknown-balance")
        assert report["result"] == "passed"
        denied = await live.client.get("/v1/procurement/account", headers=auth("finance"))
        assert denied.status_code == 503, denied.text
        live.report(
            dict(
                page=report,
                api_status=denied.status_code,
                error=denied.json(),
                injection="stopped this test's supplier process",
            )
        )
    finally:
        await live.close()


async def test_d7_same_business_across_assistant_workspace_and_original_entry(procurement):
    from tests.test_d4_procurement_integration import commit, proposal
    from tests.test_p7_procurement_integration import quote

    c = procurement
    q = (await quote(c, "ci-seat", 1)).json()
    sid, p = await proposal(
        c,
        [{"item_id": "ci-seat", "quantity": 1, "assignee_ids": ["emp"], "quote": q["quote"]}],
        5500,
    )
    row = await commit(c, sid, p)
    live = ProcurementApplication(c)
    try:
        await live.start()
        await live.browser("approve", "lead", row["id"], purpose="设计研发工具")
        final = await live.until(row["id"], "succeeded")
        report = await browser(
            live,
            phase="cross-entry",
            action="consistency",
            requestId=row["id"],
            sessionId=sid,
            business=final["business"],
        )
        assert report["result"] == "passed"
        live.report(dict(page=report, final=final))
    finally:
        await live.close()


@pytest.mark.parametrize("switch_identity", [False, True])
async def test_d7_authentic_late_account_response_cannot_restore_sensitive_data(
    procurement, switch_identity
):
    c = procurement

    class DelayedApplication(ProcurementApplication):
        def spawn(self, label, code):
            if label == "api":
                code = (
                    "import asyncio,sys; from tests.p8_response_barrier import serve; "
                    "factory=asyncio.SelectorEventLoop if sys.platform=='win32' "
                    "else asyncio.new_event_loop; runner=asyncio.Runner(loop_factory=factory); "
                    f"runner.run(serve({self.port},{str(self.output)!r}))"
                )
            return super().spawn(label, code)

    live = DelayedApplication(c)
    (live.output / "target-path").write_text("/v1/procurement/account", encoding="utf-8")
    task = None

    async def wait_file(name):
        async with asyncio.timeout(55):
            while not (live.output / name).exists():
                if task and task.done():
                    await task
                await asyncio.sleep(0.1)

    try:
        await live.start()
        task = asyncio.create_task(
            browser(
                live,
                phase="late-switch" if switch_identity else "late-revoke",
                action="late",
                switchIdentity=switch_identity,
                armedFile=str(live.output / "armed"),
                capturedFile=str(live.output / "captured.json"),
                clearedFile=str(live.output / "cleared"),
                sentFile=str(live.output / "sent.json"),
            )
        )
        await wait_file("captured.json")
        captured = json.loads((live.output / "captured.json").read_text())
        assert captured["status"] == 200
        if not switch_identity:
            directory = (
                await live.client.get("/v1/memory/organization", headers=auth("admin"))
            ).json()
            response = await live.client.put(
                "/v1/memory/organization",
                headers=auth("admin"),
                json=dict(
                    expected_version=directory["version"],
                    departments=directory["departments"],
                    systems=directory["systems"],
                    members=[
                        {**m, "active": False} if m["id"] == "finance" else m
                        for m in directory["members"]
                    ],
                ),
            )
            assert response.status_code == 200, response.text
            denied = await live.client.get("/v1/procurement/account", headers=auth("finance"))
            assert denied.status_code == 403, denied.text
        await wait_file("cleared")
        (live.output / "release").write_text("send exact original bytes", encoding="utf-8")
        report = await task
        assert report["sensitiveStayedCleared"]
        assert json.loads((live.output / "sent.json").read_text()) == captured
        live.report(dict(page=report, captured=captured, original_bytes_preserved=True))
    finally:
        (live.output / "release").write_text("cleanup release", encoding="utf-8")
        if task and not task.done():
            await task
        await live.close()
