"""Browser closeout on D3/D6/P8 fixtures, with real loopback HTTP."""

import asyncio
import json
import os
import shutil
import socket
import subprocess
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
import uvicorn
from apps.api import approvals
from fastapi.staticfiles import StaticFiles
from psycopg import sql
from redis import Redis
from starlette.routing import Mount

from tests.test_asset_inventory_integration import assets, closed, opa_server
from tests.test_assistant_unfinished_integration import _stale_correction
from tests.test_c3_choice_fix_integration import OFFBOARDING, ORIGINAL
from tests.test_d2_assistant_integration import new
from tests.test_d3_assistant_integration import ScriptedModel, install
from tests.test_d6_personnel_integration import script, setup
from tests.test_p5_onboarding_integration import business_today, prepare_person, prepare_template
from tests.test_p8_onboarding_continuation_integration import returned_partial

__all__ = ["assets", "closed", "opa_server"]
pytestmark = pytest.mark.integration
ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = ROOT / "tmp/assistant-closeout-browser-20261118"
DIST = EVIDENCE / "web-build-01-dist"
C3_DIALOGUE = {
    "assistant_events",
    "assistant_routings",
    "assistant_runs",
    "assistant_turns",
    "memory_sessions",
}


@pytest.fixture(autouse=True)
def dedicated_services():
    db = urlsplit(os.environ["DATABASE_URL"])
    assert (db.hostname, db.port) == ("127.0.0.1", 55942)
    assert db.path.startswith("/caseflow_verify_"), "use scripts.verify_integration"
    assert os.environ["REDIS_URL"] == "redis://127.0.0.1:55943/5"
    assert os.environ["ASSISTANT_MODEL_ENABLED"] == "false"
    assert os.environ["PLANNING_PROVIDERS"] == "[]"
    with Redis.from_url(os.environ["REDIS_URL"]) as cache:
        assert cache.ping()


def save(directory, filename, data):
    (directory / filename).write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")


async def database(c):
    """Count and fingerprint complete rows in the verifier's isolated database."""
    async with c["service"].connection() as conn, conn.transaction():
        await conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        tables = await conn.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename"
        )
        result = {}
        for row in await tables.fetchall():
            name = row["tablename"]
            rows = await conn.execute(
                sql.SQL("SELECT to_jsonb(t)::text AS row FROM {} AS t ORDER BY 1").format(
                    sql.Identifier("public", name)
                )
            )
            encoded = "\n".join(r["row"] for r in await rows.fetchall()).encode()
            result[name] = {"rows": rows.rowcount, "sha256": sha256(encoded).hexdigest()}
        audit = await conn.execute(
            "SELECT id,action,actor,request_id,payload->>'snapshot_id' AS snapshot_id, "
            "payload->>'person_id' AS person_id,payload->>'status' AS status, "
            "to_jsonb(a)::text AS full_row FROM audit_events a ORDER BY id"
        )
        events = []
        for event in await audit.fetchall():
            event["sha256"] = sha256(event.pop("full_row").encode()).hexdigest()
            events.append(event)
        return result, events


def evidence(case):
    target = EVIDENCE / f"{case}-{uuid4().hex[:8]}"
    target.mkdir()
    return target


async def browser(c, monkeypatch, output, case, **settings):
    """Use the fixture's real routes, policies and PG without replacing responses."""
    dist = EVIDENCE / os.getenv("CASEFLOW_CLOSEOUT_DIST", DIST.name)
    assert dist.resolve().parent == EVIDENCE.resolve(), "use a frozen build inside evidence"
    assert (dist / "index.html").is_file(), "freeze the approved frontend build first"
    monkeypatch.setattr(approvals, "WEB_DIST", dist)
    app = c["api"]
    # Match before the inherited production mount, which still points at the shared dist.
    app.router.routes.insert(0, Mount("/approval-assets", app=StaticFiles(directory=dist)))
    (entry,) = sorted(dist.glob("index-*.js"))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        host, port = listener.getsockname()
        server = uvicorn.Server(uvicorn.Config(app, lifespan="off", access_log=False))
        serving = asyncio.create_task(server.serve(sockets=[listener]))
        runtime = output / "browser-runtime"
        runtime.mkdir()
        try:
            async with asyncio.timeout(10):
                while not server.started:
                    if serving.done():
                        serving.result()
                        raise RuntimeError("local HTTP server exited before startup")
                    await asyncio.sleep(0.02)
            config = {
                "baseUrl": f"http://{host}:{port}",
                "output": str(output),
                "case": case,
                "build": dist.name,
                "bundle": {
                    "path": f"/approval-assets/{entry.name}",
                    "sha256": sha256(entry.read_bytes()).hexdigest(),
                },
            }
            config.update(settings)
            node = shutil.which("node")
            assert node, "Node.js required"
            result = await asyncio.to_thread(
                subprocess.run,
                [node, str(ROOT / "scripts/conversation_closeout_browser.mjs")],
                cwd=ROOT,
                env={
                    **os.environ,
                    "CASEFLOW_CLOSEOUT_BROWSER": json.dumps(config),
                    "TEMP": str(runtime),
                    "TMP": str(runtime),
                },
                capture_output=True,
                encoding="utf-8",
                timeout=150,
            )
            (output / "browser-stderr.log").write_text(result.stderr, encoding="utf-8")
            assert result.returncode == 0, f"{output}\n{result.stderr}"
        finally:
            server.should_exit = True
            await asyncio.wait_for(serving, timeout=10)


async def run_and_compare(c, monkeypatch, output, case, allowed, **settings):
    before, audit_before = await database(c)
    try:
        await browser(c, monkeypatch, output, case, **settings)
    finally:
        after, audit_after = await database(c)
        changed = sorted(
            table for table in before.keys() | after.keys() if before[table] != after[table]
        )
        appended = audit_after[len(audit_before) :]
        prefix_unchanged = audit_before == audit_after[: len(audit_before)]
        audit_ok = prefix_unchanged and not appended
        if case == "c3" and (output / "browser.json").is_file():
            browser_report = json.loads((output / "browser.json").read_text("utf-8"))
            snapshot_id = browser_report.get("inventorySnapshotId")
            audit_ok = (
                prefix_unchanged
                and snapshot_id is not None
                and [event["action"] for event in appended]
                == ["inventory.started", "inventory.observed"]
                and all(
                    event["actor"] in ("hr", "user:hr")
                    and event["snapshot_id"] == snapshot_id
                    and event["request_id"] is None
                    for event in appended
                )
                and appended[0]["person_id"] == "emp"
                and appended[1]["status"] == "complete"
            )
        audited_allowed = allowed | ({"audit_events"} if audit_ok else set())
        unexpected = sorted(set(changed) - audited_allowed)
        save(
            output,
            "pg-diff.json",
            dict(
                before=before,
                after=after,
                changed=changed,
                unexpected=unexpected,
                audit=dict(prefix_unchanged=prefix_unchanged, appended=appended, verified=audit_ok),
            ),
        )
        assert not unexpected, unexpected
        assert audit_ok, appended


def record_model(output, model):
    save(
        output,
        "model-inputs.json",
        [
            dict(
                business=ctx["business"],
                content=ctx["user"]["content"],
                observation_count=len(ctx["observations"]),
            )
            for ctx in model.contexts
        ],
    )


async def test_c3_page_selects_only_offboarding(assets, monkeypatch):
    c = assets
    output = evidence("c3")
    await setup(c)
    await prepare_person(c, "peer", username="c3_peer")
    model = ScriptedModel(script)
    install(c, model)
    try:
        await run_and_compare(
            c,
            monkeypatch,
            output,
            "c3",
            C3_DIALOGUE | {"asset_inventory_snapshots"},
            actor="hr",
            original=ORIGINAL,
            selected=OFFBOARDING,
        )
    finally:
        record_model(output, model)
    assert len(model.contexts) == 3
    assert all(
        ctx["business"] == "offboarding" and ctx["user"]["content"] == OFFBOARDING
        for ctx in model.contexts
    )


def onboarding_model(context):
    observations = context["observations"]
    if not observations:
        return dict(intent="onboarding", queries=[dict(tool="people", query="Trusted hr")])
    person = observations[0]["items"][0]["ref"]
    if len(observations) == 1:
        return dict(intent="onboarding", queries=[dict(tool="templates", ref=person)])
    return dict(
        intent="onboarding",
        candidate=dict(
            action="prepare_onboarding", evidence=[person, observations[1]["items"][0]["ref"]]
        ),
    )


async def test_c3_page_onboarding_keeps_selected_fields_after_reload(closed, monkeypatch):
    c = closed
    output = evidence("c3-onboarding")
    c["api"].state.supplier_client = c["provider"]
    start = business_today() + timedelta(days=2)
    foreign_date = (start + timedelta(days=101)).isoformat()
    foreign_repo = "foreign-repo"
    await prepare_template(c)
    await prepare_person(c, "hr", username="c3_self_onboarding", employment_start=start)
    selected = f"给 Trusted hr 办入职 {start.isoformat()}到岗 仓库改为front"
    other = f"给 Trusted emp 办离职 {foreign_date}生效 仓库改为{foreign_repo}"
    original = other + "；" + selected
    model = ScriptedModel(onboarding_model)
    install(c, model)
    try:
        await run_and_compare(
            c,
            monkeypatch,
            output,
            "c3-onboarding",
            C3_DIALOGUE,
            actor="hr",
            original=original,
            selected=selected,
            startDate=start.isoformat(),
            endDate=(start + timedelta(days=60)).isoformat(),
            repoName="front",
            repoId=c["refs"]["front", "repo_id"],
            foreignDate=foreign_date,
            foreignRepo=foreign_repo,
        )
    finally:
        record_model(output, model)
    assert [len(ctx["observations"]) for ctx in model.contexts] == [0, 1, 2]
    assert all(
        ctx["business"] == "onboarding" and ctx["user"]["content"] == selected
        for ctx in model.contexts
    )


async def test_c6_page_returned_unverified_is_read_only(closed, monkeypatch):
    c = closed
    output = evidence("c6")
    original, cid, _, _ = await returned_partial(c)
    sid = await new(c, "onboarding")
    await _stale_correction(c, cid)
    await run_and_compare(
        c,
        monkeypatch,
        output,
        "c6",
        set(),
        actor="emp",
        sid=sid,
        originalId=original["id"],
        correctionId=cid,
    )
