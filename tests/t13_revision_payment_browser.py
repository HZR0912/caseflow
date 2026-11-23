import asyncio
import subprocess
from threading import Event
from types import SimpleNamespace

import pytest

from tests.p7_browser_acceptance import ProcurementApplication
from tests.test_p0_p1_http_closure import closed, opa_server
from tests.test_p7_operations_integration import facts
from tests.test_p7_procurement_integration import decide, detail, procurement
from tests.test_t12_revision_integration import submitted_workspace

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration


async def test_cancelled_browser_wait_keeps_process_output(tmp_path, monkeypatch):
    started, release = Event(), Event()

    def process(*args, **kwargs):
        started.set()
        assert release.wait(5)
        return subprocess.CompletedProcess([], 1, "browser output", "browser error")

    monkeypatch.setattr(subprocess, "run", process)
    live = SimpleNamespace(output=tmp_path, browser_count=0, url="http://localhost", env={})
    evidence = tmp_path / "00-p7-revise_after_payment-emp"
    evidence.mkdir()
    task = asyncio.create_task(ProcurementApplication.browser(live, "revise_after_payment"))
    assert await asyncio.to_thread(started.wait, 5)
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    async with asyncio.timeout(3):
        while not (evidence / "stderr.log").exists():  # noqa: ASYNC110 - subprocess output
            await asyncio.sleep(0.02)
    assert (evidence / "stdout.log").read_text() == "browser output"
    assert (evidence / "stderr.log").read_text() == "browser error"


async def test_timeout_preserves_edge_process_output(tmp_path, monkeypatch):
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("node", 100, output=b"before timeout", stderr=b"edge error")

    monkeypatch.setattr(subprocess, "run", timeout)
    live = SimpleNamespace(output=tmp_path, browser_count=0, url="http://localhost", env={})
    with pytest.raises(subprocess.TimeoutExpired):
        await ProcurementApplication.browser(live, "revise_after_payment")
    evidence = tmp_path / "00-p7-revise_after_payment-emp"
    assert (evidence / "stdout.log").read_bytes() == b"before timeout"
    assert (evidence / "stderr.log").read_bytes() == b"edge error"


@pytest.mark.parametrize("legal", [False, True], ids=["over-capacity", "remaining-item"])
async def test_review_open_before_payment(procurement, legal):
    c = procurement
    live = ProcurementApplication(c)
    ready, paid = live.output / "quote-ready", live.output / "payment-ready"
    try:
        await live.start()
        purpose = "原单付款期间的席位修订"
        _, parent = await submitted_workspace(c, purpose=purpose)
        original = await detail(c, parent)
        async with asyncio.TaskGroup() as group:
            browser = group.create_task(
                live.browser(
                    "revise_after_payment",
                    request_id=parent,
                    purpose=purpose,
                    quoteReady=str(ready),
                    paymentReady=str(paid),
                    legal=legal,
                )
            )
            async with asyncio.timeout(90):
                while not ready.exists():  # noqa: ASYNC110 - separate Edge process signals via file
                    await asyncio.sleep(0.1)
            approval = await decide(c, parent, original["plan_hash"], "procurement", "lead")
            evidence = live.output / "00-p7-revise_after_payment-emp"
            for name in ("network-and-result.json", "desktop.png", "mobile.png"):
                assert (evidence / name).is_file(), f"no checkpoint before payment: {name}"
            assert approval.is_success, approval.text
            await live.until(parent, "blocked")
            before = await facts(c, parent)
            paid.touch()
        report = browser.result()
        evidence = live.output / "00-p7-revise_after_payment-emp"
        assert (evidence / "network-and-result.json").is_file(), evidence
        assert len([r for r in report["requests"] if r["path"].endswith("/revise")]) == 1
        after = await facts(c, parent)
        assert after == before

        def counts(snapshot):
            return {
                "orders": len(snapshot["supplier"]["orders"]),
                "balance_cents": snapshot["supplier"]["balance_cents"],
                "ledger_entries": len(snapshot["ledger"]["items"]),
                **{
                    k: len(snapshot[k]) for k in ("requests", "operations", "relations", "receipts")
                },
            }

        current = await detail(c, parent)
        live.report(
            {
                "parent": parent,
                "plan_hash": current["plan_hash"],
                "original_status": current["status"],
                "revision_scope": current["revision_scope"],
                "before": counts(before),
                "after": counts(after),
                "ledger_unchanged": True,
            }
        )
    finally:
        await live.close()
