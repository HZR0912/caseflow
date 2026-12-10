"""Paid Phase L1 browser acceptance; explicit approval and an isolated DB are mandatory."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import pytest
from dotenv import dotenv_values
from scripts.procurement_v2_live_budget import ROLLBACK_LIVE_PATH, read_live_budget
from scripts.rollback_live_llm_guard import (
    APPROVAL_ENV,
    HARD_CAP_ENV,
    HOST_ENV,
    PRICE_ENV,
    PROVIDER_FILE_ENV,
    PROXY_READY_ENV,
    PROXY_TOKEN_ENV,
    TRACE_ENV,
    _validated_provider,
    read_trace,
    runtime_environment,
    verify_step_evidence,
)

from tests import rollback_aftercare_browser as legacy
from tests.assistant_model_sample import GOALS, MAX_CALLS
from tests.p7_browser_acceptance import ROOT
from tests.t15_allocation_unknown_browser import T15BrowserApplication, seed_personnel
from tests.test_aftercare_rebind_intake import aftercare, credentials
from tests.test_d2_assistant_integration import BASE, confirm, new, ok, post
from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p7_procurement_integration import procurement

__all__ = ["aftercare", "closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration
DRIVER = ROOT / "scripts/rollback_aftercare_live_llm_browser.mjs"
ENV_NAMES = (APPROVAL_ENV, HOST_ENV, HARD_CAP_ENV, PRICE_ENV)
ARTIFACT_ROOT = ROOT / "tmp/sol_swarm_plan/acceptance_live_llm"
RUN_ID = uuid4().hex
CAPABILITY = "CASEFLOW_LIVE_LLM_TESTER_PROXY"
FIXTURE_SETTINGS = (
    "DATABASE_URL",
    "REDIS_URL",
    "OPA_URL",
    "EXECUTION_ENCRYPTION_KEY",
    "PROVIDER_SERVICE_IDENTITY",
    "PROVIDER_GRANT_SECRET",
    "AUTH_CREDENTIALS",
    "MOCKCORP_URL",
    "MOCKCORP_CODE_SEAT_LIMIT",
)


def _budget():
    return read_live_budget(ROLLBACK_LIVE_PATH)


def _check_approval():
    assert os.getenv(APPROVAL_ENV) == "yes", "STOP: explicit live test approval required"
    assert os.getenv(HOST_ENV), "STOP: pin the approved HTTPS host"
    assert os.getenv(HARD_CAP_ENV) == "yes" or os.getenv(PRICE_ENV) == "yes", (
        "STOP: independently verify pricing ceiling or provider side hard limit"
    )


def _provider():
    _check_approval()
    path = Path(os.getenv("CASEFLOW_LIVE_LLM_PROVIDER_FILE", ROOT / ".env")).resolve()
    raw = dotenv_values(path, interpolate=False).get("PLANNING_PROVIDERS")
    details = _validated_provider(
        raw or "",
        os.environ[HOST_ENV],
        hard_cap=os.getenv(HARD_CAP_ENV) == "yes",
        price_attested=os.getenv(PRICE_ENV) == "yes",
    )
    assert details[2] == "gpt-6.2-sol", "unexpected configured model"
    return raw, details[2]


def _fixture_environment(settings):
    return (
        runtime_environment()
        | {key: settings[key] for key in FIXTURE_SETTINGS}
        | {
            "ENV": "test",
            "OBSERVATION_ENABLED": "false",
            "MOCKCORP_TRANSPORT": "mcp_stdio",
            "MOCKCORP_PROVIDER_GRANT_SECRET": settings["PROVIDER_GRANT_SECRET"],
            "ASSISTANT_MODEL_ENABLED": "false",
            "ASSISTANT_BUDGET_UNLIMITED": "false",
            "PYTHONPATH": str(ROOT),
        }
    )


async def _node(script, env, *, timeout_s=180):
    node = shutil.which("node")
    assert node, "Node with installed Playwright is required"
    with tempfile.TemporaryDirectory(prefix="edge-", dir=ROOT / "tmp") as scratch:
        return await asyncio.to_thread(
            subprocess.run,
            [node, str(script)],
            cwd=ROOT,
            env=runtime_environment() | env | {"TEMP": scratch, "TMP": scratch},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout_s,
            check=False,
        )


class LiveApplication(T15BrowserApplication):
    def __init__(self, c, output, *, paid=True):
        super().__init__(c)
        self.env = _fixture_environment(self.env)
        self.output = output
        self.output.mkdir(parents=True)
        self.trace_file = output / "model.jsonl"
        self.paid = paid
        self.model = "gpt-6.2-sol"

    def spawn(self, label, code, *, api_env=None, module=None):
        assert not (self.output / ".env").exists()
        argv = ["-m", module, "api", str(self.port)] if module else ["-c", code]
        with (self.output / f"{label}.log").open("ab") as stream:
            proc = subprocess.Popen(
                [sys.executable, *argv],
                cwd=self.output,
                env=api_env or self.env,
                stdout=stream,
                stderr=stream,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        self.processes.append(proc)
        return proc

    async def start_api(self, label="api"):
        assert (ROOT / "apps/web/dist/index.html").is_file(), "build actual Edge assets first"
        if not self.paid:
            return await super().start_api(label)
        raw, self.model = _provider()
        env = (
            self.env
            | {key: os.environ[key] for key in ENV_NAMES if key in os.environ}
            | {
                "PLANNING_PROVIDERS": raw,
                "ASSISTANT_MODEL_ENABLED": "true",
                "ASSISTANT_BUDGET_UNLIMITED": "true",
                "ASSISTANT_ROUND_USD": "1.00",
                TRACE_ENV: str(self.trace_file),
            }
        )
        self.api = self.spawn(label, None, api_env=env, module="scripts.rollback_live_llm_guard")
        async with asyncio.timeout(35):
            while self.api.poll() is None:
                try:
                    ready = (await self.client.get("/readyz", timeout=1)).status_code == 200
                except httpx.HTTPError:
                    ready = False
                if ready:
                    return
                await asyncio.sleep(0.1)
        raise AssertionError(f"paid API exited; inspect {self.output}")

    async def browser(self, action, actor="emp", request_id=None, **kwargs):
        output = self.output / f"p7-{self.browser_count:02d}-{action}"
        self.browser_count += 1
        config = dict(
            baseUrl=self.url,
            output=str(output),
            action=action,
            actor=actor,
            requestId=request_id,
            **kwargs,
        )
        result = await _node(
            ROOT / "scripts/p7_browser_acceptance.mjs",
            {
                "CASEFLOW_P7_BROWSER": json.dumps(config),
                "TMP": str(self.output),
                "TEMP": str(self.output),
            },
        )
        report = output / "browser.json"
        assert result.returncode == 0 and report.is_file(), f"Edge action failed: {output}"
        dto = json.loads(report.read_text(encoding="utf-8"))
        assert dto["result"] == "passed"
        return dto


def _contract(expected_path, touchpoint=None, **expect):
    return dict(expected_path=expected_path, touchpoint=touchpoint, **expect)


def _model(touchpoint, **kwargs):
    return _contract("MODEL_REQUIRED", touchpoint, **kwargs)


RULE = _contract("RULE_REQUIRED")
REPLAY = _contract("REPLAY")
INTAKE = _model("procurement_intake", schema="turn_proposal.v2")
MANIFEST = {
    "entry": {
        "chinese-intake": INTAKE,
        "purpose-intake": INTAKE,
        "cached-entry-turn-1": RULE,
        "cached-entry-turn-2": RULE,
    },
    "unknown": {"unknown-intake": INTAKE},
    "restore": {"restore-history": RULE, "restore-continuation": _model("procurement_turn")},
    "investigation": {
        "condition-investigation": _model("procurement_investigation", readonly_tool_evidence=True)
    },
    "independent": {
        "independent-purpose": _model("procurement_turn"),
        "independent-replay": REPLAY,
    },
    "aftercare": {
        "colloquial-aftercare": _model("submitted_aftercare", schema="aftercare_intent.v1"),
        "colloquial-replay": REPLAY,
        "negated": RULE,
        "mixed": RULE,
    },
    "explain": {
        "followup-explanation": _model("followup_explain", schema="followup.v1"),
        "followup-replay": REPLAY,
    },
}


def _ledger_prefix(state, calls):
    rows = state["reservations"][:calls]
    return {
        **state,
        "calls": calls,
        "reservations": rows,
        "reserved_usd": str(sum((Decimal(row["usd"]) for row in rows), Decimal(0))),
    }


async def edge(app, case, action, **inputs):
    dest = app.output / f"{case}-{action}-{uuid4().hex[:8]}"
    dest.mkdir()
    index = hashlib.sha256((ROOT / "apps/web/dist/index.html").read_bytes()).hexdigest()
    config = dict(origin=app.url, action=action, out=str(dest), index=index, **inputs)
    spec = {
        name: {
            **item,
            **({"selected_branch": inputs["intent"]} if name == "colloquial-aftercare" else {}),
        }
        for name, item in MANIFEST[action].items()
    }
    legacy.save(
        dest / "manifest.json",
        dict(
            run_id=RUN_ID,
            suite="rollback-aftercare-live-llm",
            case=case,
            steps=spec,
            ui_sha256=index,
        ),
    )
    before, old = _budget(), read_trace(app.trace_file)
    result = await _node(DRIVER, {"CASEFLOW_ROLLBACK_LIVE_BROWSER": json.dumps(config)})
    end, all_rows = _budget(), read_trace(app.trace_file)
    assert all_rows[: len(old)] == old
    rows = all_rows[len(old) :]
    outcome = json.loads((dest / "edge.json").read_text(encoding="utf-8"))
    assert result.returncode == 0 and outcome["passed"], f"Edge step failed: {dest}"
    observations = outcome["observations"]
    assert [o["step"] for o in observations] == list(spec), dest
    parents = {o["parent_trace"] for o in observations}
    assert len(parents) == len(observations)
    assert all(event["parent_trace"] in parents for event in rows), (
        "unaccounted call/decision in step window"
    )
    verdicts = []
    cursor = before
    for observation in observations:
        step, parent = observation["step"], observation["parent_trace"]
        related = [row for row in rows if row["parent_trace"] == parent]
        count = sum(type(row.get("reservation_seq")) is int for row in related)
        state = _ledger_prefix(end, cursor["calls"] + count)
        result = verify_step_evidence(
            {
                **spec[step],
                "parent_trace": parent,
                "endpoint_host": os.environ[HOST_ENV],
                "requested_model": app.model,
            },
            related,
            cursor,
            state,
        )
        verdicts.append(dict(step=step, parent_trace=parent, **result))
        cursor = state
    assert cursor == end
    legacy.save(dest / "verdict.json", verdicts)
    return outcome


async def legacy_edge(config):
    result = await _node(
        DRIVER,
        {
            "CASEFLOW_ROLLBACK_LIVE_BROWSER": json.dumps(
                {
                    "action": "legacy",
                    "legacy": config,
                }
            )
        },
    )
    timeline = Path(config["out"]) / "timeline.json"
    assert result.returncode == 0, f"rule control failed: {timeline}"
    proof = json.loads(timeline.read_text(encoding="utf-8"))
    assert proof["passed"]
    return proof


def _setup(c, case, *, paid=True):
    _check_approval()
    db = urlsplit(c["holder"][0].database_url)
    assert (db.hostname, db.port, db.username) == ("127.0.0.1", 15432, "caseflow_verify")
    assert re.fullmatch(r"/caseflow_verify_[0-9a-f]{32}", db.path)
    assert c["holder"][0].redis_url == "redis://127.0.0.1:16379/12"
    root = Path(os.getenv("CASEFLOW_LIVE_LLM_EVIDENCE", ARTIFACT_ROOT)).resolve()
    return LiveApplication(c, root / RUN_ID / f"{case}-{uuid4().hex[:8]}", paid=paid)


async def _read(app, sid, actor="lead"):
    return ok(await app.client.get(f"{BASE}/{sid}", headers=auth(actor)))


async def _no_writes(app):
    counts = await legacy.db_frame(app.c)
    return {
        k: v
        for k, v in counts.items()
        if k == "execution_runs" or any(x in k for x in ("approval", "receipt", "effect", "ledger"))
    }, app.c["store"].snapshot(app.c["tenant"])


@pytest.mark.parametrize(
    ("case", "phase", "approvals"),
    [
        ("L-Q1", "lead-entry", 0),
        ("L-Q1", "session-race", 0),
        ("L-Q1", "workspace-reset", 0),
        ("L-Q2", "restore-stock", 1),
        ("L-Q3", "workspace-successor", 1),
        ("L-Q3", "workspace-submit-first", 2),
        ("L-Q3", "workspace-discard-first", 2),
        ("L-Q3", "workspace-switch", 1),
        ("L-Q5", "refund-unknown", 0),
        ("L-Q5", "refund-legacy", 0),
    ],
)
async def test_l_rule_controls(procurement, case, phase, approvals):
    app = _setup(procurement, f"{case}-{phase}", paid=False)
    before_budget = _budget()
    server = None
    async with httpx.AsyncClient(trust_env=False) as upstream:
        try:
            seed = {}
            if phase == "refund-unknown":
                proxy = legacy.SupplierProxy(upstream, app.supplier_port)
                server = await asyncio.start_server(proxy.handle, "127.0.0.1", 0)
                await app.start_supplier()
                app.env.update(
                    MOCKCORP_TRANSPORT="http",
                    MOCKCORP_URL=f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}",
                )
                await app.start_api()
                app.start_worker()
                seed = await legacy.paid_pair(app, app.output)
                await legacy.prepare_unknown(app, seed, proxy, app.output)
            else:
                await app.start()
                if phase == "refund-legacy":
                    seed = await legacy.paid_pair(app, app.output, attach=False)
                    await legacy.seed_legacy_refund(app, seed, app.output)
                    await legacy.seed_p5_isolation(app, seed, app.output)
                elif phase == "restore-stock":
                    seed = await legacy.paid_pair(app, app.output, attach=False, quantity=3)
            baseline = await legacy.db_frame(procurement)
            frozen = await _no_writes(app)
            shots = app.output / "screens"
            shots.mkdir()
            config = dict(
                seed,
                phase=phase,
                origin=app.url,
                out=str(app.output),
                shots=str(shots),
                index=hashlib.sha256((ROOT / "apps/web/dist/index.html").read_bytes()).hexdigest(),
            )
            if phase == "restore-stock":
                async with asyncio.TaskGroup() as group:
                    browser = group.create_task(legacy_edge(config))
                    group.create_task(legacy.consume_one_stock_seat(app, seed, app.output, browser))
            else:
                await legacy_edge(config)
            final = await legacy.db_frame(procurement)
            assert final["approval_requests"] - baseline["approval_requests"] == approvals
            if not approvals:
                assert await _no_writes(app) == frozen
            verdict = verify_step_evidence(
                RULE, read_trace(app.trace_file), before_budget, _budget()
            )
            legacy.save(app.output / "rule-verdict.json", dict(phase=phase, **verdict))
        finally:
            try:
                await app.close()
            finally:
                if server is not None:
                    server.close()
                    await server.wait_closed()


async def test_l_q1_entry(procurement):
    app = _setup(procurement, "L-Q1")
    try:
        await app.start()
        before = await _no_writes(app)
        await edge(app, "L-Q1", "entry", actor="lead")
        await edge(app, "L-Q1", "unknown", actor="lead")
        assert await _no_writes(app) == before
    finally:
        await app.close()


async def _seed_turn(app, sid, *, text, version=0, actor="lead"):
    return ok(
        await post(
            {"client": app.client},
            f"/{sid}/turns",
            dict(
                turn_key=str(uuid4()),
                expected_version=version,
                content=text,
            ),
            actor,
        )
    )


async def _seed_history(app):
    from core.assistant.service import Conversations

    from tests.test_batch1_procurement_rules_integration import save

    await app.start()
    sid = await new({"client": app.client}, "procurement", "lead")
    first = await _seed_turn(
        app,
        sid,
        text="人员已定，办2席 ci-seat，给 emp 和 peer，用于研发构建，预算最多200元。",
    )
    current = await _seed_turn(
        app,
        sid,
        version=first["version"],
        text="办2席 ci-seat，给 emp 和 peer，用于日常维护，预算最多300元。",
    )
    assert (
        first["requirement_state"]["budget_cents"],
        current["requirement_state"]["budget_cents"],
    ) == (20000, 30000)
    c = {"client": app.client}
    current = await save(c, sid, current["version"], 2, ["emp", "peer"], who="lead", reuse=False)
    prepared = ok(
        await post(
            c, f"/{sid}/procurement-prepare", {"expected_version": current["version"]}, "lead"
        )
    )
    assert prepared["status"] == "ready"
    planned = ok(
        await post(
            c,
            f"/{sid}/proposals",
            dict(
                proposal_key=str(uuid4()),
                expected_version=current["version"],
                request=prepared["request"],
            ),
            "lead",
        )
    )
    approved = await confirm(c, sid, planned, who="lead")
    # Seed a historical, already-verified predicate whose supporting stock is gone.
    service = Conversations(app.c["service"])
    subject = app.c["subjects"]["lead"]
    async with service.approvals.connection() as conn, conn.transaction():
        params = (sid, first["version"])
        row = await (
            await conn.execute(
                "SELECT content FROM assistant_turns WHERE session_id=%s AND version=%s", params
            )
        ).fetchone()
        payload = service.open(subject, sid, row["content"])
        state = payload["requirement_state"]
        state["investigation_preconditions"] = [
            {"kind": "min_available", "item_id": "ci-seat", "required": 3}
        ]
        if not state.get("lines"):
            state["lines"] = [dict(item_id="ci-seat", quantity=3, assignee_ids=[])]
        state["lines"][0]["restore_assignees_pending"] = True
        await conn.execute(
            "UPDATE assistant_turns SET content=%s WHERE session_id=%s AND version=%s",
            (service.seal(subject, sid, payload), *params),
        )
    return sid, first["version"], approved["confirmation_id"]


async def test_l_q2_history(procurement):
    seed = _setup(procurement, "L-Q2-seed", paid=False)
    try:
        sid, version, confirmation = await _seed_history(seed)
    finally:
        await seed.close()
    app = _setup(procurement, "L-Q2")
    try:
        await app.start()
        before = await _no_writes(app)
        await edge(
            app, "L-Q2", "restore", sid=sid, actor="lead", target=version, confirmation=confirmation
        )
        assert await _no_writes(app) == before
        inquiry = await new({"client": app.client}, "procurement", "lead")
        await edge(app, "L-Q2", "investigation", sid=inquiry, actor="lead")
        assert await _no_writes(app) == before
    finally:
        await app.close()


async def test_l_q3_workspace(procurement):
    seed = _setup(procurement, "L-Q3-seed", paid=False)
    try:
        await seed.start()
        c = {"client": seed.client}
        sids = [await new(c, "procurement", "lead") for _ in range(2)]
        for sid in sids:
            await _seed_turn(
                seed, sid, text="先买后分配，采购2席 ci-seat，用于日常维护，预算最多200元。"
            )
    finally:
        await seed.close()
    app = _setup(procurement, "L-Q3")
    try:
        await app.start()
        before = await _no_writes(app)
        await edge(app, "L-Q3", "independent", sid=sids[0], other=sids[1], actor="lead")
        assert await _no_writes(app) == before
    finally:
        await app.close()


async def _explain(app, case, seed, phase, *, cents=None):
    fact = dict(
        settled_rebinds=int(phase == "rebound"),
        pending_refund_reviews=int(phase == "pending"),
        settled_refund_seats=int(cents is not None),
        settled_refund_cents=cents or 0,
    )
    before = await _no_writes(app)
    answer = await edge(
        app,
        case,
        "explain",
        sid=seed["sid"],
        root=seed["root"],
        phase=phase,
        cents=cents,
        allowed_seats=[0, 1, 2],
        aftercareFacts=fact,
    )
    async with app.c["service"].connection() as conn:
        rows = await (
            await conn.execute(
                "SELECT explanation_key, status, request_kind, request_id, fact_version "
                "FROM assistant_followup_explanations WHERE session_id=%s AND request_id=%s",
                (seed["sid"], seed["root"]),
            )
        ).fetchall()
    [row] = [
        r
        for r in rows
        if hashlib.sha256(str(r["explanation_key"]).encode()).hexdigest() == answer["key_digest"]
    ]
    assert (row["status"], row["request_kind"], row["fact_version"]) == (
        "completed",
        "approval",
        answer["fact_version"],
    )
    assert await _no_writes(app) == before


async def _asset(c, phase, monkeypatch):
    from core.assistant.routing import seat_aftercare_intent

    rebind = phase == "rebind"
    case = "L-Q4" if rebind else "L-Q5"
    if rebind:
        credentials(c, "emp", role="team_lead")
    app = _setup(c, case)
    try:
        await app.start()
        seed = await legacy.paid_pair(app, app.output, attach=not rebind)
        if phase != "b1-intake":
            await seed_personnel(app)
            if rebind:
                async with c["service"].connection() as conn, conn.transaction():
                    await conn.execute(
                        "UPDATE mockcorp_accounts SET data=data || %s::jsonb "
                        "WHERE tenant=%s AND system='money'",
                        ('{"receive_eligible":true}', c["tenant"]),
                    )
            await legacy.bind_initial(app, seed, app.output, rebind=rebind)
        if rebind:
            request_ids = app.request_ids[:]
            await app.close()
            credentials(c, "emp", role="employee")
            app = _setup(c, case)
            app.request_ids[:] = request_ids
            await app.start()
            await legacy.link_source(app, seed)
        prompt, intent = (
            ("把小王那套工具转给李四用。", "seat_rebind")
            if rebind
            else ("之前多买的一套用不上了，能把钱退回来吗？", "seat_refund")
        )
        assert seat_aftercare_intent(prompt) is None
        before = await _no_writes(app)
        await edge(app, case, "aftercare", sid=seed["sid"], prompt=prompt, intent=intent)
        assert await _no_writes(app) == before
        shots = app.output / "screens"
        shots.mkdir()
        cfg = dict(
            seed,
            origin=app.url,
            phase=phase,
            out=str(app.output),
            shots=str(shots),
            index=hashlib.sha256((ROOT / "apps/web/dist/index.html").read_bytes()).hexdigest(),
        )
        budget_before, traces = _budget(), read_trace(app.trace_file)
        await legacy_edge(cfg)
        verify_step_evidence(
            RULE, read_trace(app.trace_file)[len(traces) :], budget_before, _budget()
        )
        monkeypatch.setattr(legacy, "run_browser", legacy_edge)
        if phase == "b1-intake":
            await legacy.settle_b1(app, seed, app.output)
            await _explain(app, case, seed, "b1-settled", cents=5500)
        else:
            original_detail = legacy.detail_browser

            async def detail_with_pending(*args, **kwargs):
                result = await original_detail(*args, **kwargs)
                if kwargs.get("name") == "stopped-projection":
                    await _explain(app, case, seed, "pending")
                return result

            monkeypatch.setattr(legacy, "detail_browser", detail_with_pending)
            await legacy.advance_b2(app, cfg, seed, app.output, shots)
            await _explain(
                app,
                case,
                seed,
                "rebound" if rebind else "b2-settled",
                cents=None if rebind else 4800,
            )
    finally:
        await app.close()
        if rebind:
            credentials(c, "emp", role="employee")


async def test_l_q4_rebind(aftercare, monkeypatch):
    await _asset(aftercare, "rebind", monkeypatch)


@pytest.mark.parametrize("phase", ["b1-intake", "stop-refund"])
async def test_l_q5_refund(aftercare, phase, monkeypatch):
    await _asset(aftercare, phase, monkeypatch)


async def test_l_q6_existing_sample(procurement):
    app = _setup(procurement, "L-Q6-sample")
    try:
        await app.start()
        before, state = _budget(), await _no_writes(app)
        output = app.output / "sample"
        result = await _node(
            DRIVER,
            {
                "CASEFLOW_ROLLBACK_LIVE_BROWSER": json.dumps(
                    {
                        "action": "sample",
                        "sample": {"baseUrl": app.url, "output": str(output), "goals": GOALS},
                    }
                )
            },
        )
        assert result.returncode == 0, output
        report = json.loads((output / "network-and-result.json").read_text(encoding="utf-8"))
        assert report["sheet_generated"]
        async with app.c["service"].connection() as conn:
            runs = await (
                await conn.execute(
                    "SELECT mode, status, model_calls, usage_known, input_tokens "
                    "FROM assistant_runs ORDER BY created_at"
                )
            ).fetchall()
        calls = sum(r["model_calls"] for r in runs)
        assert 1 <= calls <= MAX_CALLS
        assert all(
            r["mode"] == "model"
            and r["status"] == "completed"
            and r["model_calls"] >= 1
            and r["usage_known"]
            and r["input_tokens"] > 0
            for r in runs
        )
        rows = [r for r in read_trace(app.trace_file) if "call_id" in r]
        assert _budget()["calls"] - before["calls"] == len(rows) == calls
        assert all(
            r["status"] == 200 and r["finish_reason"] == "stop" and r["usage_known"] for r in rows
        )
        assert await _no_writes(app) == state
        legacy.save(app.output / "sample-verdict.json", dict(model_calls=calls, business_writes=0))
    finally:
        await app.close()


class _DevelopmentSubprocess:
    """Redirect only the legacy API service child; worker/supplier never receive a provider."""

    def __getattr__(self, attr):
        return getattr(subprocess, attr)

    def Popen(self, argv, **kwargs):
        if len(argv) == 5 and argv[1:3] == [
            "-m",
            "scripts.procurement_conversation_acceptance_services",
        ]:
            env = {
                key: value for key, value in kwargs["env"].items() if key != "PLANNING_PROVIDERS"
            }
            if argv[3] == "api":
                argv = [argv[0], "-m", "scripts.rollback_live_llm_guard", "acceptance-api", argv[4]]
                env.update(
                    {
                        key: os.environ[key]
                        for key in (*ENV_NAMES, PROVIDER_FILE_ENV, TRACE_ENV)
                        if key in os.environ
                    }
                )
            kwargs["env"] = env
        return subprocess.Popen(argv, **kwargs)


def pytest_collection_modifyitems(items):
    """Opt-in plugin for the original development runner, not an alternate test bank."""
    if CAPABILITY not in os.environ:
        return
    from scripts import procurement_conversation_acceptance_tester as tester

    modules = {
        item.module
        for item in items
        if item.module.__name__.endswith(".procurement_conversation_acceptance")
    }
    assert len(modules) == 1, "legacy development runner not located"
    [module] = modules
    module.subprocess = _DevelopmentSubprocess()
    settings = module.Settings
    module.Settings = lambda **kwargs: settings(**{**kwargs, "_env_file": None})

    def proxy_reserve(provider, _payload):
        if provider.base_url != os.environ[CAPABILITY]:
            raise AssertionError("legacy tester attempted a direct provider call")
        # The loopback relay owns the sole physical-send reservation.

    tester.reserve_call = proxy_reserve


@pytest.hookimpl(hookwrapper=True)
def pytest_fixture_setup(fixturedef):
    substitute = (
        CAPABILITY in os.environ
        and fixturedef.argname == "provider"
        and fixturedef.func.__module__.endswith(".procurement_conversation_acceptance")
    )
    if not substitute:
        yield
        return
    from apps.api.settings import PlanningProvider

    def proxy_provider():
        return PlanningProvider(
            name="live-llm-tester-proxy",
            base_url=os.environ[CAPABILITY],
            model="gpt-6.2-sol",
            api_key=os.environ[PROXY_TOKEN_ENV],
            timeout_s=60,
            input_usd_per_million=0,
            output_usd_per_million=0,
        )

    original = fixturedef.func
    fixturedef.func = proxy_provider
    try:
        yield
    finally:
        fixturedef.func = original


def development(batch):
    """Invoke the frozen `--development` entry with a credential-free tester process."""
    import time

    from scripts import procurement_conversation_acceptance as acceptance

    _check_approval()
    out = Path(os.getenv("CASEFLOW_LIVE_LLM_EVIDENCE", ARTIFACT_ROOT)).resolve() / RUN_ID
    out.mkdir(parents=True)
    secret_file = str(Path(os.getenv(PROVIDER_FILE_ENV, ROOT / ".env")).resolve())
    shared = {key: os.environ[key] for key in ENV_NAMES if key in os.environ} | {
        PROVIDER_FILE_ENV: secret_file,
        TRACE_ENV: str(out / "development.jsonl"),
    }
    token = uuid4().hex + uuid4().hex
    ready = out / "tester-proxy.port"
    cmd = [sys.executable, "-m", "scripts.rollback_live_llm_guard", "tester-proxy", "0"]
    server = subprocess.Popen(
        cmd,
        cwd=out,
        env=runtime_environment()
        | shared
        | {
            "PYTHONPATH": str(ROOT),
            PROXY_READY_ENV: str(ready),
            PROXY_TOKEN_ENV: token,
        },
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    original_subprocess = acceptance.subprocess
    argv = sys.argv[:]
    try:
        deadline = time.monotonic() + 20
        while not ready.exists() and server.poll() is None and time.monotonic() < deadline:
            time.sleep(0.1)
        assert ready.is_file() and server.poll() is None, "guarded tester relay failed to start"
        port = int(ready.read_text(encoding="utf-8"))
        assert 0 < port < 65536
        forwarded = shared | {
            CAPABILITY: f"http://127.0.0.1:{port}",
            PROXY_TOKEN_ENV: token,
            "PYTEST_PLUGINS": "tests.rollback_aftercare_live_llm_browser",
        }

        class RunnerSubprocess:
            def __getattr__(self, attr):
                return getattr(original_subprocess, attr)

            def run(self, argv, **kwargs):
                if argv[1:3] == ["-m", "scripts.verify_integration"]:
                    kwargs["env"] = kwargs["env"] | forwarded
                return original_subprocess.run(argv, **kwargs)

        acceptance.subprocess = RunnerSubprocess()
        cases = (
            []
            if batch == "default"
            else [part for case in ("L01", "L02", "N01", "N02") for part in ("--case", case)]
        )
        sys.argv = [
            str(ROOT / "scripts/procurement_conversation_acceptance.py"),
            "--development",
            *cases,
        ]
        with pytest.MonkeyPatch.context() as patch:
            patch.setenv("CASEFLOW_LIVE_BUDGET", str(ROLLBACK_LIVE_PATH))
            before = _budget()
            result = acceptance.main()
        after = _budget()
        rows = read_trace(shared[TRACE_ENV])
        sends = [row for row in rows if type(row.get("reservation_seq")) is int]
        assert len(sends) == after["calls"] - before["calls"]
        assert {row["process_role"] for row in sends} == {"api", "tester"}
        assert all(
            after["reservations"][row["reservation_seq"] - 1]["label"] == row["call_id"]
            for row in sends
        )
        legacy.save(
            out / "development-verdict.json",
            dict(
                batch=batch,
                exit_code=result,
                product_calls=sum(row["process_role"] == "api" for row in sends),
                tester_calls=sum(row["process_role"] == "tester" for row in sends),
            ),
        )
        return result
    finally:
        acceptance.subprocess = original_subprocess
        sys.argv = argv
        server.terminate()
        server.wait(timeout=10)


def main():
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "suite", choices=["edge", "sample", "development-default", "development-canary"]
    )
    args = parser.parse_args()
    _check_approval()
    if args.suite.startswith("development-"):
        return development(args.suite.removeprefix("development-"))
    env = runtime_environment() | {
        key: os.environ[key]
        for key in (
            *ENV_NAMES,
            PROVIDER_FILE_ENV,
            "DATABASE_URL",
            "REDIS_URL",
            "CASEFLOW_LIVE_LLM_EVIDENCE",
        )
        if key in os.environ
    }
    db = urlsplit(env.get("DATABASE_URL", ""))
    assert (db.hostname, db.port, db.username) == ("127.0.0.1", 15432, "caseflow_verify")
    assert env["REDIS_URL"] == "redis://127.0.0.1:16379/12"
    out = (
        Path(os.getenv("CASEFLOW_LIVE_LLM_EVIDENCE", ARTIFACT_ROOT)).resolve() / RUN_ID / "runtime"
    )
    out.mkdir(parents=True)
    env.update(
        ENV="test",
        PYTHONPATH=str(ROOT),
        ALEMBIC_CONFIG=str(ROOT / "alembic.ini"),
        ASSISTANT_MODEL_ENABLED="false",
        CASEFLOW_LIVE_LLM_EVIDENCE=str(out.parent.parent),
    )
    script = str(ROOT / "tests/rollback_aftercare_live_llm_browser.py")
    selection = [
        "-k",
        "test_l_q6_existing_sample" if args.suite == "sample" else "not test_l_q6_existing_sample",
    ]
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "scripts.verify_integration",
            script,
            *selection,
            "-q",
            "--tb=short",
        ],
        env=env,
        cwd=out,
        check=False,
    ).returncode


if __name__ == "__main__":
    raise SystemExit(main())
