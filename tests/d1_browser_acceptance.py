"""D1 real pages; synthetic business fixture, real PG/OPA/API/worker/supplier."""

import asyncio
import contextlib
import json
import re
import shutil
import subprocess

import pytest

from tests.p5_browser_acceptance import ROOT
from tests.p7_browser_acceptance import ProcurementApplication
from tests.test_p0_p1_http_closure import closed, opa_server, submit  # noqa: F401
from tests.test_p6_personnel_integration import intake
from tests.test_p7_procurement_integration import procurement  # noqa: F401

pytestmark = pytest.mark.integration


async def test_five_identities_two_interfaces_real_pages(procurement):  # noqa: F811
    live = ProcurementApplication(procurement)
    revoke_task = None
    try:
        forbidden = await submit(procurement, who="back_emp", department="back")
        mine = await submit(procurement)
        personnel = await intake(procurement)
        await live.start()
        for entry in ("/approvals", "/traces", "/eval"):
            response = await live.client.get(entry)
            assert response.status_code == 200
            assert "no-store" in response.headers["cache-control"]
            for asset in re.findall(r'(?:src|href)="(/approval-assets/[^\"]+)"', response.text):
                assert (await live.client.get(asset)).status_code == 200
        output = live.output / "d1-pages"
        runtime = live.output / "browser-runtime"
        runtime.mkdir(exist_ok=True)

        async def revoke_fixture_member():
            marker = output / "revoke-request.json"
            for _ in range(2400):
                if marker.exists():
                    assert json.loads(marker.read_text())["actor"] == "emp"
                    async with procurement["service"].connection() as conn:
                        await conn.execute(
                            "UPDATE org_members SET active=false WHERE tenant=%s AND id=%s",
                            (procurement["tenant"], "emp"),
                        )
                    (output / "revoked.json").write_text('{"revoked":true}', encoding="utf-8")
                    return
                await asyncio.sleep(0.1)
            raise AssertionError("browser did not reach revocation scenario")

        revoke_task = asyncio.create_task(revoke_fixture_member())
        result = await asyncio.to_thread(
            subprocess.run,
            [shutil.which("node"), str(ROOT / "scripts/d1_browser_acceptance.mjs")],
            env={
                **live.env,
                "CASEFLOW_D1_BROWSER": json.dumps(
                    {
                        "baseUrl": live.url,
                        "output": str(output),
                        "forbiddenId": forbidden["id"],
                        "requestId": mine["id"],
                        "personnelId": personnel["id"],
                    }
                ),
                "TMP": str(runtime),
                "TEMP": str(runtime),
            },
            cwd=ROOT,
            capture_output=True,
            encoding="utf-8",
            timeout=240,
        )
        (live.output / "d1-browser.stdout.log").write_text(result.stdout, encoding="utf-8")
        (live.output / "d1-browser.stderr.log").write_text(result.stderr, encoding="utf-8")
        assert result.returncode == 0, result.stderr + "\n" + str(output)
        await revoke_task
        assert (
            live.api.poll() is None and live.worker.poll() is None and live.supplier.poll() is None
        )
        report = json.loads((output / "network-and-result.json").read_text(encoding="utf-8"))
        assert report["result"] == "passed" and len(report["roles"]) == 5
        print("D1 real page evidence:", output)
    finally:
        if revoke_task and not revoke_task.done():
            revoke_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await revoke_task
        await live.close()
