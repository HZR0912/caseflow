"""Independent U1–U8 acceptance: real Edge, disposable DB, count-only evidence."""

import asyncio
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from secrets import token_urlsafe
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import httpx
import psycopg
import pytest
import pytest_asyncio
from core.db.pools import approval_pool, supplier_pool
from psycopg import sql
from psycopg.types.json import Jsonb
from redis import Redis
from scripts.procurement_company_directory import prepare_company_directory
from scripts.procurement_v2_live_budget import (
    MIN_USD,
    ROLLBACK_LIVE_PATH,
    read_live_budget,
)
from scripts.rollback_live_llm_guard import (
    APPROVAL_ENV,
    HARD_CAP_ENV,
    HOST_ENV,
    PRICE_ENV,
    TRACE_ENV,
    _validated_provider,
    read_trace,
    runtime_environment,
    verify_step_evidence,
)

from tests.p5_browser_acceptance import LiveApplication
from tests.test_p0_p1_http_closure import closed, opa_server
from tests.test_p7_procurement_integration import procurement

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration
ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "tmp/ux-human-assistant" / uuid4().hex[:12]
REDIS = "redis://127.0.0.1:16379/12"
CASES = (
    "Q1",
    "Q1b",
    "Q1c",
    "Q2a",
    "Q2b",
    "Q2budget",
    "Q3a",
    "Q3b",
    "Q3-no-budget",
    "Q3-inquiry",
    "Q3-ordinary",
    "Q4",
    "Q4-required",
    "Q5",
    "Q5-race",
    "Q5-zero",
    "Q5-offline",
    "Q6",
    "Q6-high",
    "Q6-pending",
    "Q7-rebind",
    "Q7-refund",
    "Q7-unpaid",
    "Q7-unauthorized",
    "Q7-unknown",
    "Q8",
)
LIVE = ("Q1", "Q2a", "Q3a", "Q3b", "Q4", "Q6", "Q7-rebind", "Q7-refund", "Q8")
STOCK = {
    "Q1c": 2,
    "Q3a": 2,
    "Q3b": 3,
    "Q3-no-budget": 3,
    "Q3-inquiry": 2,
    "Q4": 2,
    "Q4-required": 2,
}


def save(path, dto):
    path.write_text(json.dumps(dto, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def runtime(cwd):
    return runtime_environment() | {
        "PYTHONPATH": str(ROOT),
        "TMP": str(cwd),
        "TEMP": str(cwd),
        "ENV": "test",
        "PLANNING_PROVIDERS": "[]",
        "ASSISTANT_MODEL_ENABLED": "false",
        "ASSISTANT_BUDGET_USD": "0",
        "ASSISTANT_BUDGET_UNLIMITED": "false",
        "OBSERVATION_ENABLED": "false",
        "REDIS_URL": REDIS,
    }


@pytest.fixture
def ux_database(monkeypatch):
    base = urlsplit(os.environ.get("DATABASE_URL", ""))
    assert (base.scheme, base.hostname, base.port, base.username) == (
        "postgresql",
        "127.0.0.1",
        15432,
        "caseflow_verify",
    ), "U7 requires the private verification PostgreSQL service"
    assert os.environ.get("REDIS_URL") == REDIS, "U7 requires verification Redis DB 12"
    OUT.mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(OUT)
    assert not Path(".env").exists(), "U7 runtime must not contain a dotenv file"
    name = "caseflow_verify_" + uuid4().hex
    admin = urlunsplit(base._replace(path="/postgres"))
    url = urlunsplit(base._replace(path="/" + name))
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        try:
            migration = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "alembic",
                    "-c",
                    str(ROOT / "alembic.ini"),
                    "upgrade",
                    "head",
                ],
                env=runtime(OUT) | {"DATABASE_URL": url},
                cwd=OUT,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=60,
                check=False,
            )
            assert migration.returncode == 0, "U7 disposable database migration failed"
            monkeypatch.setenv("DATABASE_URL", url)
            monkeypatch.setenv("PLANNING_PROVIDERS", "[]")
            monkeypatch.setenv("ASSISTANT_MODEL_ENABLED", "false")
            yield url
        finally:
            conn.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


@pytest.fixture
def supplier_connections(ux_database):
    with supplier_pool(ux_database) as pool:
        yield pool


@pytest_asyncio.fixture
async def approval_connections(ux_database):
    async with approval_pool(ux_database) as pool:
        yield pool


def listen_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class ExamApplication(LiveApplication):
    def __init__(self, c, output):
        # The legacy constructor inherits os.environ and writes outside U7's evidence tree.
        self.c, self.output = c, output
        self.output.mkdir()
        self.queue = "caseflow:verify-ux:" + uuid4().hex
        self.redis = Redis.from_url(REDIS)
        self.redis.ping()
        self.processes, self.request_ids = [], []
        self.port, self.supplier_port = listen_port(), listen_port()
        while self.supplier_port == self.port:
            self.supplier_port = listen_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.client = httpx.AsyncClient(base_url=self.url, timeout=3, trust_env=False)
        self.trace_file = output / "model.jsonl"
        self.quote_file = output / "supplier-quotes.txt"
        settings = c["holder"][0]
        self.env = runtime(output) | {
            "DATABASE_URL": settings.database_url,
            "OPA_URL": settings.opa_url,
            "MOCKCORP_URL": f"http://127.0.0.1:{self.supplier_port}",
            "MOCKCORP_TRANSPORT": "http",
            "MOCKCORP_CODE_SEAT_LIMIT": "1000",
            "EXECUTION_ENCRYPTION_KEY": settings.execution_encryption_key.get_secret_value(),
            "PROVIDER_SERVICE_IDENTITY": settings.provider_service_identity.get_secret_value(),
            "PROVIDER_GRANT_SECRET": settings.provider_grant_secret.get_secret_value(),
            "MOCKCORP_PROVIDER_GRANT_SECRET": settings.provider_grant_secret.get_secret_value(),
            "AUTH_CREDENTIALS": json.dumps(
                [value.model_dump(mode="json") for value in settings.auth_credentials]
            ),
            "UX_SUPPLIER_QUOTE_FILE": str(self.quote_file),
        }

    def spawn(self, label, code, *, provider_env=None):
        assert not (self.output / ".env").exists()
        args = (
            ["-m", "scripts.rollback_live_llm_guard", "api", str(self.port)]
            if provider_env is not None
            else ["-c", code]
        )
        process = subprocess.Popen(
            [sys.executable, *args],
            cwd=self.output,
            env=self.env | (provider_env or {}),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.processes.append(process)
        return process

    async def ready(self, process, url, label):
        async with asyncio.timeout(35):
            while process.poll() is None:
                try:
                    if (await self.client.get(url)).status_code == 200:
                        return
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(0.1)
        raise AssertionError(f"U7 {label} exited before readiness (exit {process.returncode})")

    async def start(self, provider_env, case):
        self.supplier = self.spawn(
            "supplier",
            "import uvicorn; from apps.mockcorp.main import app; "
            "from tests.ux_human_assistant_browser import supplier_quote_observation; "
            "app.middleware('http')(supplier_quote_observation); "
            f"uvicorn.run(app,host='127.0.0.1',port={self.supplier_port},access_log=False)",
        )
        await self.ready(self.supplier, self.env["MOCKCORP_URL"] + "/healthz", "supplier")
        if provider_env:
            self.api = self.spawn(
                "api",
                None,
                provider_env=provider_env
                | {
                    TRACE_ENV: str(self.trace_file),
                },
            )
            await self.ready(self.api, "/readyz", "guarded API")
        elif case in {"Q3a", "Q3b", "Q3-no-budget", "Q4"}:
            self.api = self.spawn(
                "api-scripted",
                "import asyncio,sys,uvicorn; from apps.api.main import app; "
                "from tests.ux_human_assistant_browser import install_scripted_interpreter; "
                f"install_scripted_interpreter(app,{case!r}); "
                "factory=asyncio.SelectorEventLoop if sys.platform=='win32' "
                "else asyncio.new_event_loop; runner=asyncio.Runner(loop_factory=factory); "
                "runner.run(uvicorn.Server(uvicorn.Config(app,"
                f"host='127.0.0.1',port={self.port},access_log=False)).serve())",
            )
            await self.ready(self.api, "/readyz", "scripted API")
        else:
            await self.start_api()


def install_scripted_interpreter(app, case):
    """Replay only interpreter output; rules, tools, API, DB and supplier stay real."""
    from apps.api.assistant import interpreter_model
    from apps.api.settings import Settings
    from core.assistant.procurement_conversation import stock_draft_condition
    from core.assistant.procurement_interpreter import ProcurementInterpreterModel
    from fastapi import Request

    from tests.test_investigation_subgraph import call, completion

    def reply(request):
        envelope = json.loads(request.content)
        if case == "Q4":
            return completion(
                proposal={
                    "schema_version": 2,
                    "ops": [
                        {"op": "add_line", "item_id": "ci-seat", "quantity": 2},
                    ],
                }
            )
        if "tools" not in envelope:
            return completion(
                proposal={
                    "schema_version": 2,
                    "ops": [
                        {
                            "op": "add_line",
                            "item_id": "ci-seat",
                            "quantity": 3,
                            "reuse_mode": "required",
                        },
                        {"op": "set_draft_meta", "purpose": "夜间构建"},
                    ],
                }
            )
        if any(message["role"] == "tool" for message in envelope["messages"]):
            return completion()
        return completion(
            calls=[
                call("read_catalog", '{"query":"ci-seat"}', "catalog"),
                call("read_reusable_licenses", '{"item_id":"ci-seat"}', "stock"),
            ]
        )

    offline = Settings(
        _env_file=None,
        assistant_model_enabled=True,
        assistant_budget_unlimited=True,
        planning_providers=[
            {
                "name": "ux-scripted",
                "base_url": "https://ux-model.invalid/v1",
                "model": "ux-scripted",
                "api_key": "offline-placeholder",
                "input_usd_per_million": 0,
                "output_usd_per_million": 0,
            }
        ],
    )

    async def provider(request: Request):
        try:
            body = await request.json()
        except ValueError:
            body = {}
        text = body.get("content", "")
        enabled = (case == "Q4" and text == "再增加一项 ci-seat，采购 2 席") or (
            case != "Q4" and bool(stock_draft_condition(text))
        )
        if not enabled:
            yield interpreter_model(request)
            return
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(reply), trust_env=False
        ) as client:
            yield ProcurementInterpreterModel(offline, client=client)

    app.dependency_overrides[interpreter_model] = provider


async def supplier_quote_observation(request, call_next):
    response = await call_next(request)
    if request.method == "POST" and request.url.path in (
        "/v1/money/quotes",
        "/v1/money/quotes/confirm",
    ):
        # Only verb/response counters; no quote DTO, headers, query or signed token.
        kind = "issue" if request.url.path.endswith("/quotes") else "verify"
        await asyncio.to_thread(record_supplier_quote, kind, response.status_code)
    return response


def record_supplier_quote(kind, status):
    with Path(os.environ["UX_SUPPLIER_QUOTE_FILE"]).open("a", encoding="ascii") as handle:
        handle.write(f"{kind} {status}\n")


async def seed_company(c, case):
    roster = await prepare_company_directory(c)
    tokens = {item.user_id: token_urlsafe(24) for item in roster if item.user_id != "service"}
    creds = [
        item.model_copy(
            update={
                "token_sha256": hashlib.sha256(
                    tokens[item.user_id].encode(),
                ).hexdigest()
            }
        )
        if item.user_id in tokens
        else item
        for item in roster
    ]
    if case == "Q6-pending":
        creds = [item for item in creds if item.user_id != "senior_manager_01"]
    c["holder"][0] = c["api"].state.settings = c["holder"][0].model_copy(
        update={"auth_credentials": creds},
    )
    quantity = STOCK.get(case)
    tenant = c["tenant"]
    async with c["service"].connection() as conn:
        await conn.execute(
            "UPDATE mockcorp_accounts SET data=data||'{\"receive_eligible\":true}' "
            "WHERE tenant=%s AND system='money'",
            (tenant,),
        )
        if quantity:
            order = {
                "id": "ux-seeded-stock",
                "item": "ci-seat",
                "quantity": quantity,
                "purchased_at": datetime.now(UTC).isoformat(),
                "refunded_cents": 0,
                "total_cents": 5500 * quantity,
            }
            await conn.execute(
                "UPDATE mockcorp_state SET state=jsonb_set(state,'{orders,ux-seeded-stock}',%s) "
                "WHERE tenant=%s",
                (Jsonb(order), tenant),
            )
            await conn.execute(
                "INSERT INTO mockcorp_asset_metadata "
                "(tenant,system,resource_type,resource_id,department_id,data,version) "
                "VALUES (%s,'money','license','ux-seeded-stock','front',%s,1)",
                (
                    tenant,
                    Jsonb(
                        {
                            "subscription_status": "active",
                            "currency": "CNY",
                            "cost_department_id": "front",
                        }
                    ),
                ),
            )
    return tokens


TABLES = {
    "proposal": "assistant_proposals",
    "confirmation": "assistant_confirmations",
    "submission": "assistant_submissions",
    "application": "approval_requests",
    "rebind_case": "procurement_seat_rebind_cases",
    "refund_case": "procurement_seat_refund_cases",
}


async def frame(app):
    counts = dict.fromkeys(TABLES, 0)
    tenant = app.c["tenant"]
    async with app.c["service"].connection() as conn, conn.transaction():
        await conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        for key, table in TABLES.items():
            row = await (
                await conn.execute(
                    sql.SQL("SELECT count(*) AS n FROM {}").format(
                        sql.Identifier(table),
                    )
                )
            ).fetchone()
            counts[key] = row["n"]
        state = (
            await (
                await conn.execute("SELECT state FROM mockcorp_state WHERE tenant=%s", (tenant,))
            ).fetchone()
        )["state"]
        journal = await (
            await conn.execute(
                "SELECT response->>'operation' AS operation, count(*) AS n FROM mockcorp_receipts "
                "WHERE tenant=%s AND status_code BETWEEN 200 AND 299 GROUP BY 1",
                (tenant,),
            )
        ).fetchall()
    operations = {row["operation"]: row["n"] for row in journal}
    lines = (
        app.quote_file.read_text(encoding="ascii").splitlines() if app.quote_file.exists() else []
    )
    return counts | {
        "quote": sum(s.startswith("issue ") for s in lines),
        "quote_verify": sum(s.startswith("verify ") for s in lines),
        "order": len(state["orders"]),
        "payment": operations.get("money.create_order", 0),
        "delivery": len(state["seats"]),
        "refund": len(state["refunds"]),
        "balance_cents": state["balance_cents"],
    }


async def observe_checkpoints(app, process, case):
    n = 0
    baseline = await frame(app)
    save(app.output / "baseline.json", baseline)
    while not process.done():
        pending = app.output / f"checkpoint-{n}.json"
        if not pending.exists():
            await asyncio.sleep(0.04)
            continue
        message = json.loads(pending.read_text(encoding="utf-8"))
        if message.get("control") == "external-stock-drift":
            assert case == "Q3b"
            async with app.c["service"].connection() as conn:
                await conn.execute(
                    "UPDATE mockcorp_state SET state=jsonb_set(state,"
                    "'{orders,ux-seeded-stock,quantity}', '1') WHERE tenant=%s",
                    (app.c["tenant"],),
                )
        if message.get("control") == "pause-execution":
            assert case == "Q6-high" and hasattr(app, "worker")
            app.stop(app.worker)
            del app.worker
        if message.get("control") == "start-execution":
            assert case in {
                "Q6",
                "Q6-high",
                "Q7-rebind",
                "Q7-refund",
                "Q7-unauthorized",
                "Q7-unknown",
            }
            assert not hasattr(app, "worker")
            app.start_worker()
        after = await frame(app)
        result = {"counts": after, "delta": {k: after[k] - baseline[k] for k in baseline}}
        save(app.output / f"ledger-{n}.json", result)
        n += 1
    return baseline


def live_environment():
    assert os.getenv(APPROVAL_ENV) == "yes", "BLOCKED: explicit paid U7 approval required"
    assert os.getenv("CASEFLOW_UX_RESUME_APPROVED") == "yes", (
        "BLOCKED: adjudicate the existing claimed launch before paid continuation"
    )
    assert ROLLBACK_LIVE_PATH.is_file(), "BLOCKED: existing shared budget ledger required"
    raw = os.getenv("CASEFLOW_UX_LIVE_PROVIDER_JSON", "")
    provider = _validated_provider(
        raw,
        os.getenv(HOST_ENV),
        hard_cap=os.getenv(HARD_CAP_ENV) == "yes",
        price_attested=os.getenv(PRICE_ENV) == "yes",
    )
    assert provider[2] == "gpt-6.2-sol", "BLOCKED: unexpected paid model"
    budget = read_live_budget(ROLLBACK_LIVE_PATH)
    assert budget.get("launch_claimed") is True
    assert budget["calls"] < budget["max_calls"]
    assert Decimal(budget["cap_usd"]) - Decimal(budget["reserved_usd"]) >= MIN_USD
    return {
        key: os.environ[key]
        for key in (APPROVAL_ENV, HOST_ENV, HARD_CAP_ENV, PRICE_ENV)
        if key in os.environ
    } | {
        "PLANNING_PROVIDERS": raw,
        "ASSISTANT_MODEL_ENABLED": "true",
        "ASSISTANT_BUDGET_UNLIMITED": "true",
        "ASSISTANT_ROUND_USD": "1.0",
    }


def ledger_prefix(ledger, end):
    rows = ledger["reservations"][:end]
    return ledger | {
        "calls": end,
        "reservations": rows,
        "reserved_usd": str(
            sum((Decimal(row["usd"]) for row in rows), Decimal(0)),
        ),
    }


def live_evidence(app, before, browser):
    after = read_live_budget(ROLLBACK_LIVE_PATH)
    trace = read_trace(app.trace_file)
    observed = {row["parent_trace"]: row for row in browser["network"] if "parent_trace" in row}
    assert trace and all(row["parent_trace"] in observed for row in trace), (
        "Uncorrelated/missing live product evidence"
    )
    groups = {
        parent: [row for row in trace if row["parent_trace"] == parent] for parent in observed
    }
    checks = []
    cursor = before
    ordered = sorted(
        groups.items(),
        key=lambda pair: min(
            (row["reservation_seq"] for row in pair[1] if type(row.get("reservation_seq")) is int),
            default=0,
        ),
    )
    for parent, rows in ordered:
        sends = [row for row in rows if "call_id" in row]
        decisions = [row for row in rows if row.get("decision_source") == "model"]
        state = ledger_prefix(after, cursor["calls"] + len(sends)) if sends else cursor
        required = observed[parent].get("expected_model")
        checks.append(
            {
                "step": observed[parent]["step"],
                "stage": required,
                **verify_step_evidence(
                    {
                        "expected_path": "MODEL_REQUIRED" if required or sends else "RULE_REQUIRED",
                        "parent_trace": parent,
                        "endpoint_host": os.environ[HOST_ENV],
                        "requested_model": "gpt-6.2-sol",
                        "readonly_tool_evidence": required == "procurement_investigation",
                        "touchpoint": required
                        or (decisions[-1]["touchpoint"] if decisions else None),
                    },
                    rows,
                    cursor,
                    state,
                ),
            }
        )
        cursor = state
    assert cursor == after and any(row["stage"] and row["model_calls"] for row in checks), (
        "Required natural turn did not adopt a real paid response"
    )
    save(
        app.output / "live-verdict.json",
        {
            "steps": checks,
            "calls": after["calls"] - before["calls"],
            "reserved_usd": str(Decimal(after["reserved_usd"]) - Decimal(before["reserved_usd"])),
        },
    )


async def run_exam(c, case, provider_env=None):
    assert shutil.which("node"), "Node with Playwright and Edge is required"
    index = ROOT / "apps/web/dist/index.html"
    assert index.is_file(), "Build compiled web assets before U7"
    tokens = await seed_company(c, case)
    app = ExamApplication(c, OUT / (case + ("-live" if provider_env else "-deterministic")))
    terminal = app.output / "result.json"
    try:
        budget = read_live_budget(ROLLBACK_LIVE_PATH) if provider_env else None
        await app.start(provider_env, case)
        cfg = {
            "origin": app.url,
            "out": str(app.output),
            "case": case,
            "live": bool(provider_env),
            "tokens": tokens,
            "index": hashlib.sha256(index.read_bytes()).hexdigest(),
        }
        baseline = await frame(app)
        process = asyncio.create_task(
            asyncio.to_thread(
                subprocess.run,
                [shutil.which("node"), str(ROOT / "scripts/ux_human_assistant_browser.mjs")],
                cwd=app.output,
                env=runtime(app.output) | {"CASEFLOW_UX_BROWSER": json.dumps(cfg)},
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=300,
                check=False,
            )
        )
        try:
            await observe_checkpoints(app, process, case)
        finally:
            result = await process
        browser_path = app.output / "steps.json"
        browser = (
            json.loads(browser_path.read_text(encoding="utf-8")) if browser_path.exists() else {}
        )
        after = await frame(app)
        save(
            terminal,
            {
                "case": case,
                "browser": browser.get("passed", False),
                "first_failure": browser.get("first_failure"),
                "exit": result.returncode,
                "delta": {k: after[k] - baseline[k] for k in baseline},
            },
        )
        assert result.returncode == 0 and browser.get("passed"), (
            f"U-{case} failed at {browser.get('first_failure', 'browser launch')}; {app.output}"
        )
        if provider_env:
            live_evidence(app, budget, browser)
        else:
            assert not app.trace_file.exists()
    finally:
        await app.close()


@pytest.mark.parametrize("case", CASES)
async def test_deterministic(procurement, case):
    await run_exam(procurement, case)


@pytest.fixture
def authorized_live():
    return live_environment()


@pytest.mark.parametrize("case", LIVE)
async def test_live_guarded(authorized_live, procurement, case):
    await run_exam(procurement, case, authorized_live)
