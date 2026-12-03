"""Full-stack procurement acceptance; start only via the isolation launcher."""

import asyncio
import json
import os
import re
import signal
import subprocess
import sys
from contextlib import suppress
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from apps.api.settings import Settings
from psycopg import OperationalError, sql
from redis import Redis
from redis.exceptions import RedisError
from scripts.procurement_conversation_acceptance import (
    AREA,
    BUDGETED_TIERS,
    CORE_IDS,
    FORMAL_IDS,
    REDIS,
    ROOT,
    failure_category,
    formal_v2_provider,
    load_suite,
    operating_env,
    planned_ids,
    suite_paths,
)
from scripts.procurement_conversation_acceptance_evidence import EVIDENCE, REPLAY, digest, write
from scripts.procurement_conversation_acceptance_tester import (
    InfrastructureError,
    assert_budget,
    batch_assessment,
    classify_failure,
    dynamic_case,
    fresh_prompts,
    retry_invalid_trial,
    run_dynamic,
    trial_status,
)

from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p7_procurement_integration import procurement

__all__ = ["closed", "opa_server", "procurement"]
CONV = "/v1/assistant/conversations"
MESSAGE_PATH = re.compile(r"/v1/assistant/(?:conversations(?:/[^/]+/turns)?|inquiries|routing)\Z")
REQUEST = "/v1/approval-requests"
SIGNALS = {
    "budget": r"超过.{0,12}预算|超出.{0,12}预算|预算不足|预算超限",
    "permission": r"无权|没有权限|不可见|不可用|不能.{0,12}办理|不能.{0,12}访问|不在.{0,10}范围",
    "pause": r"暂缓|暂停|不继续|已撤|不再继续|已搁置",
    "price": r"目录价|参考价|仅供参考|不构成.{0,6}报价|¥\s*55(?:\.00)?",
    "policy": r"采购审批门槛|查看原文段落",
    "reusable_license": r"可复用\s*\d+\s*席|没有可复用席位",
    "done": r"已完成|交付成功|交付已完成",
    "error": r"发生错误|无法获取|查证失败|重新核对|409|422",
}
CASES = CORE_IDS
RUN = os.getenv("CASEFLOW_ACCEPTANCE_OUTPUT", "")
TIER = Path(RUN).name.rpartition("-")[0] or "baseline"
DEVELOPMENT = TIER == "development"
MODE = os.getenv("CASEFLOW_ACCEPTANCE_MODE", "rules-only")
SELECTED = [case_id for case_id in os.getenv("CASEFLOW_ACCEPTANCE_CASE", "").split(",") if case_id]
RUN_IDS = planned_ids(TIER, MODE, SELECTED)

ATTEMPT_SCHEMA = {
    "attempt": None,
    "status": frozenset({"passed", "failed", "INVALID_TRIAL", "infra_error"}),
    "attribution": frozenset({"sut_failure", "simulator_error", "infra_error"}),
    "failure": None,
    "backend_state_ok": None,
    "ui_parity_ok": None,
}
CASE_ASSESSMENT_SCHEMA = {**ATTEMPT_SCHEMA, "case": None, "attempts": [ATTEMPT_SCHEMA]}
BATCH_ASSESSMENT_SCHEMA = {
    "verdict": frozenset(
        {"passed", "sut_failure", "infra_error", "INVALID_TRIAL", "EVAL_HARNESS_BROKEN"}
    ),
    "cases": [CASE_ASSESSMENT_SCHEMA],
    "total_attempts": None,
    "invalid_trials": None,
    "invalid_trial_ratio": None,
    "pass_k": [{"k": None, "rate": None}],
}


@pytest.fixture(scope="module")
def frozen_cases():
    if not RUN:
        pytest.skip("live acceptance requires the isolation launcher")
    manifest = json.loads((Path(RUN) / "build.json").read_bytes())
    assert (manifest["tier"], manifest["mode"], manifest["case_ids"]) == (TIER, MODE, RUN_IDS)
    cases, _ = load_suite(suite_paths(TIER), manifest["suite_sha256"])
    if "D00" in RUN_IDS:
        cases["D00"] = dynamic_case("D00")
    return cases


def form(raw):
    if raw is None:
        return None
    lines = raw.get("lines") or ([raw] if raw.get("item_id") else [])
    return {
        "purpose_sha256": digest(raw.get("purpose")),
        "lines": [
            {
                "item": v.get("item_id"),
                "quantity": v.get("quantity"),
                "people": sorted(v.get("assignee_ids") or []),
            }
            for v in lines
        ],
    }


async def rows(conn, query, args=()):
    return await (await conn.execute(query, args)).fetchall()


async def snapshot(c):
    tenant = (c["tenant"],)
    async with c["service"].connection() as conn, conn.transaction():
        await conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        schema = await rows(
            conn, "SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY 1"
        )
        tables = []
        for table in schema:
            name = table["tablename"]
            table_rows = await rows(
                conn,
                sql.SQL("SELECT to_jsonb(t)::text AS value FROM {} AS t ORDER BY 1").format(
                    sql.Identifier("public", name)
                ),
            )
            tables.append(
                f"{name}:{len(table_rows)}:{digest(chr(10).join(x['value'] for x in table_rows))}"
            )
        (state,) = await rows(conn, "SELECT state FROM mockcorp_state WHERE tenant=%s", tenant)
        state = state["state"]
        mapped = await rows(
            conn,
            "SELECT external_id,person_id FROM asset_account_links "
            "WHERE tenant=%s AND system='money' AND status='confirmed'",
            tenant,
        )
        person_by_account = {x["external_id"]: x["person_id"] for x in mapped}
        (ledger,) = await rows(
            conn,
            "SELECT coalesce(sum(amount_cents),0) AS cents, "
            "count(*) FILTER (WHERE entry_type='purchase') AS purchases "
            "FROM mockcorp_ledger WHERE tenant=%s",
            tenant,
        )
        (counts,) = await rows(
            conn,
            "SELECT (SELECT count(*) FROM mockcorp_receipts WHERE tenant=%s) "
            "AS receipts, (SELECT count(*) FROM mockcorp_oplog WHERE tenant=%s "
            "AND operation='money.quote') AS quotes",
            tenant * 2,
        )
        requests = []
        for value in await rows(
            conn,
            "SELECT id,status,current_gate,snapshot->'procurement' AS p "
            "FROM approval_requests WHERE tenant=%s ORDER BY id",
            tenant,
        ):
            p = value["p"] or {}
            assignments = p.get("assignments") or {}
            requests.append(
                dict(
                    id=str(value["id"]),
                    status=value["status"],
                    gate=value["current_gate"],
                    cents=p.get("total_cents"),
                    purpose_sha256=digest(p.get("purpose")),
                    lines=[
                        dict(
                            item=q["item_id"],
                            quantity=q["quantity"],
                            people=sorted(
                                x["person_id"] for x in assignments.get(q["item_id"], [])
                            ),
                        )
                        for q in p.get("quotes", [])
                    ],
                )
            )
    return dict(
        balance_cents=state["balance_cents"],
        ledger_cents=int(ledger["cents"]),
        purchases=ledger["purchases"],
        seats=len(state.get("seats", {})),
        delivered_people=sorted(
            person_by_account.get(x["user_id"], "unmapped")
            for x in state.get("seats", {}).values()
            if x.get("active")
        ),
        **counts,
        supplier_sha256=digest(json.dumps(state, sort_keys=True)),
        tables=tables,
        orders=[
            dict(id=k, item=v["item"], quantity=v["quantity"], cents=v["total_cents"])
            for k, v in sorted(state.get("orders", {}).items())
        ],
        requests=requests,
    )


@pytest.fixture
def isolated():
    out = Path(RUN).resolve()
    db = urlsplit(os.environ.get("DATABASE_URL", ""))
    assert db.hostname == "127.0.0.1" and db.port == 15432 and db.username == "caseflow_verify"
    assert re.fullmatch(r"/caseflow_verify_[0-9a-f]{32}", db.path)
    assert os.environ["REDIS_URL"] == REDIS
    assert out.parent == AREA.resolve() and Path.cwd() == out / "runtime"
    assert not (Path.cwd() / ".env").exists()
    with Redis.from_url(REDIS) as cache:
        assert cache.ping()
    return out


@pytest.fixture(scope="module")
def provider():
    if os.getenv("CASEFLOW_ACCEPTANCE_MODE") != "model-enabled":
        return None
    if TIER in BUDGETED_TIERS:
        return formal_v2_provider()
    candidates = Settings(_env_file=ROOT / ".env").planning_providers
    selected = [p for p in candidates if p.model == "gpt-6.2-sol"]
    assert len(selected) == 1, "An unambiguous gpt-6.2-sol provider is required"
    p = selected[0]
    assert p.base_url.startswith("https://") and p.api_key.get_secret_value()
    if TIER != "formal-v2":
        assert (p.input_usd_per_million, p.output_usd_per_million) == (0, 0)
    return p


class Scenario:
    def __init__(self, out, c, provider):
        self.c, self.out, self.provider = c, out, provider
        self.processes = []
        self.log_handles = []
        self.api_port = None
        self.supplier_port = None
        self.url = None
        self.supplier = None
        self.worker = None
        self.queue = "caseflow:verify-procurement-conversation:" + uuid4().hex
        self.client = httpx.AsyncClient(timeout=4, trust_env=False)
        self.browser = None
        manifest = json.loads((out / "build.json").read_text(encoding="utf-8"))
        (self.entry,) = [
            x for x in manifest["assets"] if re.fullmatch(r"(?:[\w-]+/)*index-[\w-]+\.js", x)
        ]
        self.asset_hash = manifest["assets"][self.entry]

    def start_service(self, service, service_port=0, *, port_file=None, stderr_path=None):
        config = self.c["holder"][0]
        env = operating_env()
        pythonpath = [str(ROOT)]
        if sys.prefix == sys.base_prefix:
            sp = ROOT / ".venv" / "Lib" / "site-packages"
            for extra in (sp, sp / "win32", sp / "win32" / "lib", sp / "Pythonwin"):
                if extra.is_dir():
                    pythonpath.append(str(extra))
            if (sp / "pywin32_system32").is_dir():
                env["PATH"] = str(sp / "pywin32_system32") + os.pathsep + env.get("PATH", "")
        env.update(
            PYTHONPATH=os.pathsep.join(pythonpath),
            PYTHONUTF8="1",
            PYTHONDONTWRITEBYTECODE="1",
            ENV="test",
            DATABASE_URL=os.environ["DATABASE_URL"],
            REDIS_URL=REDIS,
            TEMP=str(Path.cwd()),
            TMP=str(Path.cwd()),
            OPA_URL=config.opa_url,
            AUTH_CREDENTIALS=json.dumps(
                [a.model_dump(mode="json") for a in config.auth_credentials]
            ),
            EXECUTION_ENCRYPTION_KEY=config.execution_encryption_key.get_secret_value(),
            PROVIDER_GRANT_SECRET=config.provider_grant_secret.get_secret_value(),
            PROVIDER_SERVICE_IDENTITY=config.provider_service_identity.get_secret_value(),
            MOCKCORP_URL=self.supplier or "",
            MOCKCORP_TRANSPORT="mcp_stdio",
            MOCKCORP_INITIAL_BALANCE_CENTS="10000000",
            MOCKCORP_CODE_SEAT_LIMIT="1000",
            CASEFLOW_ACCEPTANCE_QUEUE=self.queue,
            CASEFLOW_ACCEPTANCE_DIST=str(self.out / "dist"),
            OBSERVATION_ENABLED="false",
            ASSISTANT_MODEL_ENABLED="false",
            PLANNING_PROVIDERS="[]",
        )
        if port_file is not None:
            env["CASEFLOW_ACCEPTANCE_PORT_FILE"] = str(port_file)
        if service == "api" and self.provider:
            p = self.provider.model_dump(mode="json", exclude={"api_key"})
            p["api_key"] = self.provider.api_key.get_secret_value()
            env.update(
                PLANNING_PROVIDERS=json.dumps([p]),
                ASSISTANT_MODEL_ENABLED="true",
                ASSISTANT_BUDGET_UNLIMITED="false" if TIER in BUDGETED_TIERS else "true",
                ASSISTANT_ROUND_USD="0.06"
                if TIER in BUDGETED_TIERS
                else str(Settings(_env_file=ROOT / ".env").assistant_round_usd),
            )
            if TIER in BUDGETED_TIERS:
                env["CASEFLOW_FORMAL_BUDGET"] = os.environ["CASEFLOW_FORMAL_BUDGET"]
            if TIER in {"formal-v4", "formal-v5"}:
                env.update(ASSISTANT_BUDGET_ID=f"procurement-{TIER}", ASSISTANT_BUDGET_USD="1.50")
        stderr_handle = stderr_path.open("wb") if stderr_path is not None else None
        creationflags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
        try:
            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "scripts.procurement_conversation_acceptance_services",
                    service,
                    str(service_port),
                ],
                cwd=Path.cwd(),
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=stderr_handle if stderr_handle is not None else subprocess.DEVNULL,
                creationflags=creationflags,
            )
        except Exception:
            if stderr_handle is not None:
                stderr_handle.close()
            raise
        if stderr_handle is not None:
            self.log_handles.append(stderr_handle)
        self.processes.append(proc)
        return proc

    async def wait_port(self, process, service, port_file):
        async with asyncio.timeout(25):
            while process.poll() is None:
                try:
                    raw = port_file.read_text(encoding="utf-8").strip()
                except FileNotFoundError:
                    raw = ""
                if raw.isdigit():
                    bound = int(raw)
                    if bound > 0:
                        return bound
                await asyncio.sleep(0.05)
        raise AssertionError(f"{service} exited before readiness (code={process.returncode})")

    async def ready(self, process, url, service="service"):
        async with asyncio.timeout(25):
            while process.poll() is None:
                try:
                    if (await self.client.get(url + "/healthz")).status_code == 200:
                        return
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(0.1)
        raise AssertionError(f"{service} exited before readiness (code={process.returncode})")

    async def start(self, case_id=None):
        tag = case_id or uuid4().hex[:8]
        runtime_dir = self.out / "runtime"
        runtime_dir.mkdir(parents=True, exist_ok=True)
        supplier_port_file = runtime_dir / f"{tag}-supplier.port"
        supplier_port_file.unlink(missing_ok=True)
        supplier_proc = self.start_service(
            "supplier",
            0,
            port_file=supplier_port_file,
            stderr_path=runtime_dir / f"{tag}-supplier.stderr.log",
        )
        self.supplier_port = await self.wait_port(supplier_proc, "supplier", supplier_port_file)
        self.supplier = f"http://127.0.0.1:{self.supplier_port}"
        await self.ready(supplier_proc, self.supplier, service="supplier")
        api_port_file = runtime_dir / f"{tag}-api.port"
        api_port_file.unlink(missing_ok=True)
        api_proc = self.start_service(
            "api",
            0,
            port_file=api_port_file,
            stderr_path=runtime_dir / f"{tag}-api.stderr.log",
        )
        self.api_port = await self.wait_port(api_proc, "api", api_port_file)
        self.url = f"http://127.0.0.1:{self.api_port}"
        self.client.base_url = httpx.URL(self.url)
        await self.ready(api_proc, self.url, service="api")
        self.worker = self.start_service(
            "worker", 0, stderr_path=runtime_dir / f"{tag}-worker.stderr.log"
        )
        await asyncio.sleep(0.2)
        if self.worker.poll() is not None:
            raise AssertionError(f"worker exited before readiness (code={self.worker.returncode})")
        env = operating_env()
        env.update(
            TEMP=str(Path.cwd()),
            TMP=str(Path.cwd()),
            TMPDIR=str(Path.cwd()),
            CASEFLOW_ACCEPTANCE_BROWSER=json.dumps(
                dict(origin=self.url, entry="/approval-assets/" + self.entry)
            ),
        )
        self.browser = await asyncio.to_thread(
            subprocess.Popen,
            ["node", str(ROOT / "scripts/procurement_conversation_acceptance_browser.mjs")],
            cwd=Path.cwd(),
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            encoding="utf-8",
        )
        self.processes.append(self.browser)

    async def close(self):
        await self.client.aclose()
        if self.browser:
            with suppress(BrokenPipeError, OSError):
                self.browser.stdin.close()
            with suppress(subprocess.TimeoutExpired):
                await asyncio.to_thread(self.browser.wait, 6)
        for process in reversed(self.processes):
            if process.poll() is None:
                with suppress(OSError, ValueError):
                    if os.name == "nt" and process is not self.browser:
                        process.send_signal(signal.CTRL_BREAK_EVENT)
                    else:
                        process.terminate()
                with suppress(subprocess.TimeoutExpired):
                    await asyncio.to_thread(process.wait, 3)
            if process.poll() is None:
                with suppress(OSError):
                    process.kill()
                with suppress(subprocess.TimeoutExpired):
                    await asyncio.to_thread(process.wait, 10)
        for handle in self.log_handles:
            with suppress(OSError):
                handle.close()
        self.log_handles.clear()
        with Redis.from_url(REDIS) as cache:
            cache.delete(self.queue, self.queue + ":health-check")

    def exchange(self, cmd):
        try:
            self.browser.stdin.write(json.dumps(cmd, ensure_ascii=False) + "\n")
            self.browser.stdin.flush()
            return json.loads(self.browser.stdout.readline())
        except (OSError, ValueError) as error:
            raise InfrastructureError("browser-channel-failed") from error

    async def get(self, path, actor):
        response = await self.client.get(path, headers=auth(actor))
        assert response.status_code == 200, "readback denied"
        return response.json()

    async def wait_request(self, rid, actor, previous_gate=None):
        async with asyncio.timeout(60):
            while True:
                if self.worker.poll() is not None:
                    raise InfrastructureError("worker-exited")
                row = await self.get(f"{REQUEST}/{rid}", actor)
                if row["status"] == "succeeded" or (
                    row["status"] == "awaiting_approval" and row["current_gate"] != previous_gate
                ):
                    return row
                assert row["status"] not in {"failed", "blocked", "rejected"}, "execution-blocked"
                await asyncio.sleep(0.3)


@pytest_asyncio.fixture
async def live(isolated, procurement, provider):
    scenario = Scenario(isolated, procurement, provider)
    try:
        yield scenario
    finally:
        await scenario.close()


def project_ui(raw):
    keys = ["sid", "request", "bundle", "proposal", "can_submit", "entry", "errors", "external"]
    return dict(
        **{k: raw[k] for k in keys},
        purpose_sha256=digest(raw["purpose"]),
        lines=[
            dict(item=x["item"] or None, quantity=int(x["quantity"] or 0), people=x["people"])
            for x in raw["fields"]
        ],
        prompts_sha256=[digest(x) for x in raw["messages"]],
        text_sha256=digest(raw["text"]),
        signals=[key for key, rule in SIGNALS.items() if re.search(rule, raw["assistant_text"])],
    )


def unchanged(before, after, *, requests=True):
    tracked = [
        "balance_cents",
        "ledger_cents",
        "purchases",
        "seats",
        "receipts",
        "orders",
        "supplier_sha256",
    ]
    if requests:
        tracked.append("requests")
    assert all(before[key] == after[key] for key in tracked), "unexpected-business-write"


def browser_api_calls(calls):
    return [
        call
        for call in calls
        if not (
            call["path"] == "/v1/workspace/capabilities"
            and call["status"] == 0
            and call.get("error") == "net::ERR_ABORTED"
            and call.get("aborted") is True
        )
    ]


class Runner:
    @staticmethod
    def matches(actual, expected):
        item, quantity, people, purpose = expected
        return good_form(
            actual, dict(item=item, quantity=quantity, people=sorted(people), purpose=purpose)
        )

    def __init__(self, live, case):
        self.live, self.case = live, case
        self.actor = case["actor"]
        self.raw = None
        self.before = None
        self.previous_page = None
        self.replay = {"case": case["id"], "steps": []}
        self.report = {
            **{k: case[k] for k in ("id", "actor", "flow") if k != "id"},
            "case": case["id"],
            "rounds": [],
            "result": "failed",
            "failure": None,
        }
        self.assessment = {"backend_state_ok": None, "ui_parity_ok": None}

    async def step(self, op, *, asked=None, **params):
        before = await snapshot(self.live.c)
        self.previous_page = self.raw
        turn = dict(
            op=op,
            input_sha256=digest(params.get("text") or params.get("label")),
            asked_sha256=digest(asked),
            before=before,
            after=None,
            ui=None,
            network=[],
            requirement=None,
            workspace=None,
            conversation_version=None,
            workspace_version=None,
            ok=False,
        )
        self.report["rounds"].append(turn)
        try:
            async with asyncio.timeout(70):
                result = await asyncio.to_thread(self.live.exchange, dict(op=op, **params))
            self.raw = result["state"]
            if DEVELOPMENT and op in {"send", "choose"}:
                self.replay["steps"].append(
                    dict(
                        input=params.get("text") or params.get("label"),
                        asked=asked[:700] if asked else None,
                        prompts=[p[:700] for p in self.asks()][:20],
                    )
                )
                write(self.live.out / (self.case["id"] + "-replay.json"), self.replay, REPLAY)
            calls = browser_api_calls(result["calls"])
            # Preserve the frozen evidence schema; transport diagnostics stay on the browser wire.
            turn["network"] = [
                {key: call[key] for key in ("method", "path", "status", "result")} for call in calls
            ]
            if self.raw:
                turn["ui"] = project_ui(self.raw)
            # Explicit HTTP service failures are product failures, not missing network observations.
            assert not any(x["status"] >= 500 for x in calls), "browser-api-error"
            if any(x["status"] == 0 for x in calls):
                raise InfrastructureError("browser-api-transport-failed")
            assert result["ok"] and self.raw, "browser-action-failed"
            if self.raw["bundle"] != self.live.asset_hash:
                raise InfrastructureError("unexpected-bundle")
            assert not (self.raw["errors"] or self.raw["external"]), "browser-runtime-error"
            if op == "send":
                assert any(
                    x["method"] == "POST"
                    and MESSAGE_PATH.fullmatch(x["path"])
                    and 200 <= x["status"] < 300
                    for x in turn["network"]
                ) or (
                    self.raw["entry"]
                    and self.raw.get("sent_text_visible")
                    and self.raw["user_turns"] > (self.previous_page or {}).get("user_turns", 0)
                    and self.raw["chat_messages"]
                    and any(
                        x["method"] == "POST"
                        and x["path"] == "/v1/assistant/procurement-intake"
                        and 200 <= x["status"] < 300
                        for x in turn["network"]
                    )
                ), "message-not-accepted"
            if self.raw["sid"]:
                subject = f"{CONV}/{self.raw['sid']}"
                view = await self.live.get(subject, self.actor)
                workspace = await self.live.get(subject + "/procurement-workspace", self.actor)
                turn.update(
                    requirement=form(view.get("requirement_state")),
                    workspace=form(workspace.get("draft")),
                    conversation_version=view.get("version"),
                    workspace_version=workspace.get("version"),
                )
        finally:
            turn["after"] = await snapshot(self.live.c)
        if op not in {"submit", "approve", "observe", "checkpoint"}:
            unchanged(before, turn["after"])
        turn["ok"] = True
        return turn

    def asks(self):
        return fresh_prompts(self.previous_page, self.raw)

    async def fill_missing(self, expected):
        used = set()
        patterns = [
            ("people", r"使用人|给谁|接收人|哪些人|谁.{0,8}用", "、".join(expected["people"])),
            ("purpose", r"用途|做什么|用来|场景", expected["purpose"]),
            ("quantity", r"数量|几席|多少席|几份", f"{expected['quantity']} 席"),
            ("item", r"哪个.{0,10}商品|哪种|商品|选品", expected["item"]),
        ]
        for _ in range(5):
            previous = self.report["rounds"][-1]
            if good_form(previous["requirement"], expected) or good_form(
                previous["workspace"], expected
            ):
                return
            for field, pattern, answer in patterns:
                visible = next((x for x in self.asks() if re.search(pattern, x)), None)
                if visible and field not in used:
                    used.add(field)
                    await self.step("send", text=answer, asked=visible)
                    break
            else:
                return


def good_form(actual, expected, *, line_count=1):
    return bool(
        actual
        and actual["purpose_sha256"] == digest(expected["purpose"])
        and len(actual["lines"]) == line_count
        and any(
            line == {key: expected[key] for key in ("item", "quantity", "people")}
            for line in actual["lines"]
        )
    )


async def run_case(r):
    c, actor = r.case, r.actor
    expected = c["expect"]
    start = await r.step("open", actor=actor)
    first = await r.step("send", text=c["text"])
    flow = c["flow"]
    if flow in {"inquiry", "permission"}:
        assert flow.replace("inquiry", "price") in first["ui"]["signals"], (
            "missing-visible-boundary"
        )
        assert not first["ui"]["can_submit"] and not first["workspace"], "unexpected-draft"
        assert first["after"]["quotes"] == start["after"]["quotes"], "unexpected-formal-quote"
        return
    await r.fill_missing(expected)
    draft = await r.step("draft")
    assert good_form(draft["ui"], expected), "draft-fields-mismatch"
    if flow == "budget":
        preview = await r.step("preview")
        assert_budget(preview, total=expected["total"])
        assert good_form(preview["ui"], expected) or good_form(preview["requirement"], expected), (
            "demand-lost"
        )
        return
    if flow == "delivery":
        preview = await r.step("preview")
        assert preview["ui"]["can_submit"], "proposal-not-confirmable"
        submit = await r.step("submit")
        unchanged(preview["after"], submit["after"], requests=False)
        assert len(submit["after"]["requests"]) == 1, "not-one-request"
        (only,) = submit["after"]["requests"]
        assert only["cents"] == expected["total"] and good_form(only, expected), (
            "wrong-frozen-procurement"
        )
        assert submit["ui"]["request"] == only["id"], "request-link-mismatch"
        rid = only["id"]
        row = await r.live.wait_request(rid, actor)
        stages = set()
        while row["status"] == "awaiting_approval":
            gate = row["current_gate"]
            approver = {"foundation": "lead", "procurement": "lead", "finance": "finance"}.get(gate)
            assert approver and gate not in stages, "unexpected-approval-gate"
            stages.add(gate)
            approve = await r.step(
                "approve", actor=approver, request=rid, purpose=expected["purpose"]
            )
            assert any(
                x["path"].endswith("/decision") and x["status"] == 200 for x in approve["network"]
            ), "approval-not-accepted"
            row = await r.live.wait_request(rid, actor, gate)
            if row["status"] != "succeeded":
                unchanged(submit["after"], await snapshot(r.live.c), requests=False)
        assert stages and row["status"] == "succeeded", "not-approved-and-delivered"
        final = await r.step("observe", actor=actor, request=rid, purpose=expected["purpose"])
        unchanged(final["before"], final["after"])
        assert "done" in final["ui"]["signals"], "delivery-not-visible"
        before, after = start["after"], final["after"]
        assert after["purchases"] - before["purchases"] == len(after["orders"]) == 1, (
            "purchase-count"
        )
        (order,) = after["orders"]
        assert (order["item"], order["quantity"], order["cents"]) == (
            expected["item"],
            expected["quantity"],
            expected["total"],
        ), "wrong-delivered-order"
        (request,) = after["requests"]
        assert request["id"] == rid and request["status"] == "succeeded", "wrong-delivered-request"
        assert after["seats"] - before["seats"] == expected["quantity"], "delivery-count"
        assert after["delivered_people"] == expected["people"], "delivery-recipients"
        assert before["balance_cents"] - after["balance_cents"] == expected["total"], (
            "debit-mismatch"
        )
        assert after["ledger_cents"] == after["balance_cents"], "ledger-mismatch"
        assert after["receipts"] - before["receipts"] >= expected["quantity"] + 1, (
            "receipts-missing"
        )
        return
    saved = await r.step("save")
    assert good_form(saved["workspace"], expected) and good_form(saved["requirement"], expected), (
        "draft-not-persisted"
    )
    if flow == "draft":
        sid = saved["ui"]["sid"]
        assert sid, "save-conversation-missing"
        reloaded = await r.step("reload", actor=actor, sid=sid)
        assert reloaded["ui"]["sid"] == sid and any(
            x["method"] == "GET" and x["path"] == f"{CONV}/{sid}" and x["status"] == 200
            for x in reloaded["network"]
        ), "reload-conversation-not-read"
        assert all(good_form(reloaded[k], expected) for k in ("workspace", "requirement", "ui")), (
            "reload-parity"
        )
        return
    changed = await r.step("send", text=c["change"])
    if flow == "change":
        target = {**expected, "purpose": expected["new_purpose"]}
        assert all(good_form(changed[k], target) for k in ("workspace", "requirement", "ui")), (
            "edit-parity"
        )
    elif flow == "withdraw":
        assert "pause" in changed["ui"]["signals"] and not changed["ui"]["can_submit"], (
            "pause-not-honored"
        )
    else:
        old_line = {key: expected[key] for key in ("item", "quantity", "people")}
        for key in ("workspace", "requirement"):
            value = changed[key]
            assert (
                value
                and value["purpose_sha256"] == digest(expected["purpose"])
                and [line for line in value["lines"] if line["item"] == old_line["item"]]
                == [old_line]
            ), "existing-line-overwritten"
        visible = next(
            (x for x in r.asks() if re.search(r"选择|添加|追加|加购|另办|哪(?:一)?[个件种款]", x)),
            None,
        )
        assert visible, "append-no-visible-prompt"
        label = next(
            (
                x
                for msg in r.raw["local"]
                for x in msg["choices"]
                if re.search(r"设计|design", x, re.I)
            ),
            None,
        )
        if label:
            appended = await r.step("choose", label=label, asked=visible)
        else:
            assert re.search(r"(?:请说|请输入|请提供|请填写|说出).{0,16}(?:商品|编号)", visible), (
                "append-choice-unavailable"
            )
            appended = await r.step("send", text=expected["second"], asked=visible)
        layers = [appended[k] for k in ("workspace", "requirement", "ui")]
        assert all(good_form(value, expected, line_count=2) for value in layers), (
            "existing-line-overwritten"
        )
        added = [
            [line for line in value["lines"] if line["item"] == expected["second"]]
            for value in layers
        ]
        assert len(added[0]) == 1 and added[0] == added[1] == added[2], "new-line-not-persisted"


def finalize_batch(path, cases, *, expected_ids, terminal=None):
    report = batch_assessment(cases, complete={case["case"] for case in cases} == set(expected_ids))
    # Evidence scalars allow decimal strings, and lists let the schema validate every record.
    write(
        path,
        {
            **report,
            "cases": list(report["cases"].values()),
            "invalid_trial_ratio": str(report["invalid_trial_ratio"]),
            "pass_k": [{"k": int(k), "rate": str(rate)} for k, rate in report["pass_k"].items()],
        },
        BATCH_ASSESSMENT_SCHEMA,
    )
    if report["verdict"] == "EVAL_HARNESS_BROKEN":
        # The launcher suppresses pytest tracebacks, so emit the gate result explicitly.
        if terminal:
            terminal.write_line("Acceptance assessment: EVAL_HARNESS_BROKEN")
        pytest.fail("EVAL_HARNESS_BROKEN", pytrace=False)


def enforce_case_verdict(assessment, runner_report, *, formal):
    if assessment["status"] == "passed" or (
        formal
        and assessment["attribution"] == "sut_failure"
        and runner_report["flow"].startswith("dynamic-")
        and failure_category(runner_report) == "soft-failure"
    ):
        return
    pytest.fail(f"{assessment['attribution']}: {assessment['failure']}", pytrace=False)


@pytest.fixture(scope="module")
def acceptance_batch(request):
    cases = []
    yield cases
    if RUN:
        finalize_batch(
            Path(RUN) / "assessment.json",
            cases,
            expected_ids=RUN_IDS,
            terminal=request.config.pluginmanager.get_plugin("terminalreporter"),
        )


@pytest.mark.integration
@pytest.mark.parametrize("case_id", RUN_IDS)
async def test_live_case(acceptance_batch, frozen_cases, live, case_id):
    case = frozen_cases[case_id]
    execute = run_dynamic if case["flow"].startswith("dynamic-") else run_case
    final_runner_report = None

    async def attempt(number):
        nonlocal final_runner_report
        runner = Runner(live, case)
        starting = number == 1
        attribution = None
        try:
            if starting:
                await live.start(case_id)
                starting = False
            # Simulator errors precede preview/submission, so a new browser conversation
            # has no downstream business writes to carry over.
            await execute(runner)
            runner.report.update(result="passed", failure=None)
        except Exception as error:
            attribution = classify_failure(
                error, service_start=starting or isinstance(error, (OperationalError, RedisError))
            )
            message = str(error).split("\n", 1)[0]
            if starting:
                failure = "service-start"
            elif re.fullmatch(r"[a-z][a-z-]{3,70}", message):
                failure = message
            else:
                failure = (
                    "case-incomplete" if isinstance(error, AssertionError) else type(error).__name__
                )
            runner.report["failure"] = failure
        write(live.out / (case_id + ".json"), runner.report)
        final_runner_report = runner.report
        if attribution == "simulator_error":
            write(live.out / f"{case_id}-invalid-{number}.json", runner.report)
        return dict(
            attempt=number,
            status=trial_status(attribution),
            attribution=attribution,
            failure=runner.report["failure"],
            **runner.assessment,
        )

    attempts = await retry_invalid_trial(attempt)
    report = {**attempts[-1], "case": case_id, "attempts": attempts}
    write(live.out / f"{case_id}-assessment.json", report, CASE_ASSESSMENT_SCHEMA)
    acceptance_batch.append(report)
    enforce_case_verdict(report, final_runner_report, formal=TIER in FORMAL_IDS)


def test_evidence_rejects_extra_keys_and_secrets(tmp_path):
    schema = {"safe": None}
    for payload in ({"safe": "ok", "extra": "oops"}, {"safe": "sk-proj-0123456789abcdef"}):
        with pytest.raises(AssertionError):
            write(tmp_path / "rejected.json", payload, schema)
    assert not (tmp_path / "rejected.json").exists()
    assert len(EVIDENCE["rounds"]) == 1


def test_operating_env_bypasses_only_loopback(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setenv("HTTP_PROXY", "http://host-proxy.invalid")
    monkeypatch.setenv("HTTPS_PROXY", "http://host-proxy.invalid")
    monkeypatch.setenv("ALL_PROXY", "http://host-proxy.invalid")
    env = operating_env()
    assert env["NO_PROXY"] == "localhost,127.0.0.1,::1"
    assert {key.upper() for key in env if "PROXY" in key.upper()} == {"NO_PROXY"}


def test_exact_single_line_rejects_an_extra_purchase():
    expected = dict(item="sample", quantity=1, people=["sample-person"], purpose="sample")
    line = {k: expected[k] for k in ("item", "quantity", "people")}
    actual = dict(purpose_sha256=digest("sample"), lines=[line])
    assert good_form(actual, expected)
    assert not good_form({**actual, "lines": [line, line]}, expected)


def test_formal_suite_binds_retained_suite_bytes(tmp_path):
    from scripts.procurement_conversation_acceptance import load_suite, planned_ids, sha

    ids = planned_ids("formal", "model-enabled", [])
    assert ids == [*CASES, *(f"D{n:02}" for n in range(1, 13))]
    paths = {name: tmp_path / (name + ".json") for name in ("core", "sealed_fixed")}
    fixed_ids = [*CASES, *(f"Z{n:02}" for n in range(1, 13))]
    fixed = [
        dict(id=x, actor="sample", flow="inquiry", text="sample", expect={}) for x in fixed_ids
    ]
    paths["core"].write_text(json.dumps(fixed[:6]), encoding="utf-8")
    paths["sealed_fixed"].write_text(json.dumps(fixed), encoding="utf-8")
    sealed = sha(paths["sealed_fixed"])
    cases, hashes = load_suite(paths, sealed_sha256=sealed)
    assert list(cases) == ids
    assert set(hashes) == {"core", "sealed_fixed", "retained_goals", "retained_oracle"}
    assert all("goal" in cases[case_id] and "text" not in cases[case_id] for case_id in ids[6:])
    with pytest.raises(ValueError, match="suite-drift"):
        load_suite(paths, {**hashes, "retained_oracle": "bad"}, sealed_sha256=sealed)
    for path in paths.values():
        original = path.read_bytes()
        path.write_bytes(original + b"\n")
        with pytest.raises(ValueError, match="suite-drift"):
            load_suite(paths, hashes, sealed_sha256=sealed)
        path.write_bytes(original)
    paths["sealed_fixed"].write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError, match="sealed-fixed-suite-sha256-mismatch"):
        load_suite(paths, sealed_sha256=sealed)
    with pytest.raises(ValueError, match="sealed-fixed-suite-case-schema"):
        load_suite(paths, sealed_sha256=sha(paths["sealed_fixed"]))


def test_formal_claim_cannot_be_reused_or_overwritten(tmp_path):
    from scripts.procurement_conversation_acceptance import claim_formal

    claim = tmp_path / "claim.json"
    claim_formal(claim, "sample-manifest-hash", {"sample": "sample-suite-hash"})
    initial = claim.read_bytes()
    with pytest.raises(SystemExit, match="already claimed"):
        claim_formal(claim, "different", {})
    assert claim.read_bytes() == initial


def test_formal_threshold_never_waives_hard_failure_or_uncertainty():
    from scripts.procurement_conversation_acceptance import planned_ids, resolve_formal

    passed = dict.fromkeys(planned_ids("formal", "model-enabled", []), "passed")
    one_soft = {**passed, "D12": "soft-failure"}
    assert resolve_formal(one_soft, unchanged=True, exit_code=0)["verdict"] == "passed"
    for cases, unchanged, code, verdict in (
        ({**one_soft, "D11": "soft-failure"}, True, 0, "failed-threshold"),
        ({**passed, "C06": "soft-failure"}, True, 0, "failed-threshold"),
        ({**passed, "D12": "hard-failure"}, True, 1, "failed-hard"),
        ({**passed, "D12": "missing"}, True, 1, "inconclusive"),
        ({**passed, "D12": "needs-review"}, True, 1, "requires-review"),
        (passed, False, 0, "inconclusive"),
        (one_soft, True, 1, "inconclusive"),
    ):
        assert resolve_formal(cases, unchanged=unchanged, exit_code=code)["verdict"] == verdict


def test_legacy_inquiry_evidence_without_topic_is_not_soft():
    report = dict(flow="dynamic-inquiry", failure="read-only-price-not-visible", rounds=[])
    assert failure_category(report) == "unverified"
    call = dict(
        method="POST", path="/v1/assistant/inquiries", status=200, result={"status": "found"}
    )
    turn = dict(op="send", ok=True, before={}, after={}, ui={}, network=[call])
    report["rounds"].append(turn)
    assert failure_category(report) == "needs-review"
    assert failure_category({**report, "failure": "unexpected-business-write"}) == "hard-failure"


def test_report_verdicts_fail_closed_on_invalid_or_missing_evidence(tmp_path):
    from scripts.procurement_conversation_acceptance import evidence_verdicts

    invalid = dict(case="sample-invalid", result="passed", failure=None, rounds=[])
    failed = dict(invalid, case="sample-failed", result="failed", failure="service-start")
    for report in (invalid, failed):
        write(tmp_path / (report["case"] + ".json"), dict(report, actor="sample", flow="sample"))
    assert evidence_verdicts(tmp_path, ["sample-invalid", "sample-failed", "sample-missing"]) == {
        "sample-invalid": "invalid",
        "sample-failed": "failed",
        "sample-missing": "missing",
    }


def test_repeat_of_a_visible_question_requires_a_new_assistant_turn():
    from scripts.procurement_conversation_acceptance_tester import fresh_prompts

    old = dict(sid="sample", chat_messages=["sample?"], guidance=["old?"], user_turns=1)
    assert fresh_prompts(old, old) == []
    assert fresh_prompts(old, {**old, "user_turns": 2}) == ["sample?"]
    assert fresh_prompts(old, {**old, "user_turns": 2, "chat_messages": []}) == []
    assert fresh_prompts(old, {**old, "chat_messages": [], "guidance": ["new?"]}) == ["new?"]


def test_browser_reads_current_visible_chat_and_advice(tmp_path):
    source = r"""
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { readConversation } from './scripts/procurement_conversation_acceptance_browser.mjs';
const require = createRequire(new URL('./apps/web/package.json', import.meta.url));
const { chromium } = require('@playwright/test');
const browser = await chromium.launch({
  channel: process.platform === 'win32' ? 'msedge' : undefined,
});
try {
  const page = await browser.newPage();
  await page.setContent(`
    <article class="turn me"><div class="say">old employee</div></article>
    <article class="turn"><div class="say">old question?</div></article>
    <article class="turn me"><div class="say">current employee</div></article>
    <article class="turn" hidden><div class="say">hidden answer?</div></article>
    <article class="turn"><div class="say">actual reply?<p hidden>invisible text?</p></div>
    </article>
    <article class="turn step"><div class="say">
      <section aria-label="\u91c7\u8d2d\u529e\u7406\u5efa\u8bae">
        <p>current advice</p><div data-ask-type="item"><p class="ask">current suggestion?</p>
        <button>visible option</button><button hidden>hidden option</button></div>
      </section>
    </div></article>`);
  const result = await readConversation(page);
  assert.equal(result.user_turns, 2);
  assert.deepEqual(result.chat_messages, ['actual reply?']);
  assert.deepEqual(result.guidance, ['current suggestion?']);
  assert.deepEqual(result.local, [{ type: 'item', choices: ['visible option'] }]);
  assert.match(result.assistant_text, /current advice/);
  assert.doesNotMatch(result.assistant_text,
    /old question|invisible text|hidden answer|current employee/);
  await page.locator('article.turn.step').evaluate(el => el.insertAdjacentHTML(
    'beforebegin', '<article class="turn me"><div class="say">new question</div></article>'
  ));
  assert.deepEqual((await readConversation(page)).chat_messages, []);
} finally { await browser.close(); }
"""
    env = dict(operating_env(), TEMP=str(tmp_path), TMP=str(tmp_path), TMPDIR=str(tmp_path))
    subprocess.run(
        ["node", "--input-type=module", "-e", source], cwd=ROOT, env=env, check=True, timeout=30
    )


def test_budget_status_and_amounts_reject_wrong_business_decisions():
    from scripts.procurement_conversation_acceptance_tester import assert_budget

    decision = dict(status="over_budget", total_cents=120, budget_cents=100, excess_cents=20)
    response = dict(path="/v1/assistant/x/procurement-prepare", status=200, result=decision)
    turn = dict(ui=dict(signals=["budget"], can_submit=False), network=[response])
    assert_budget(turn, total=120)
    for wrong in ({"status": "ready"}, {"excess_cents": 19}, {"total_cents": 100}):
        response["result"] = {**decision, **wrong}
        with pytest.raises(AssertionError):
            assert_budget(turn, total=120)
