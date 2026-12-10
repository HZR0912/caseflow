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
    DEV_CANARY_IDS,
    FORMAL_IDS,
    REDIS,
    ROOT,
    failure_category,
    formal_v2_provider,
    live_budget_env,
    load_suite,
    operating_env,
    planned_ids,
    suite_paths,
)
from scripts.procurement_conversation_acceptance_evidence import (
    CANARY_CAPABILITIES,
    CANARY_EVIDENCE,
    EVIDENCE,
    REPLAY,
    capability_counts,
    digest,
    expected_capability_abort,
    validate,
    write,
)
from scripts.procurement_conversation_acceptance_tester import (
    EXTENDED_CANARIES,
    PROVIDER_DIAG_ERRORS,
    InfrastructureError,
    assert_budget,
    batch_assessment,
    classify_failure,
    dynamic_case,
    fresh_prompts,
    retry_invalid_trial,
    run_canary,
    run_dynamic,
    trial_status,
)
from scripts.procurement_conversation_dev_bank import DEV_N_IDS, bank_digest, get_scenario

from tests import procurement_dev_n_oracles as n_oracles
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
PROVIDER_DIAG_SCHEMA = {"http_status": None, "exc_type": PROVIDER_DIAG_ERRORS, "elapsed_ms": None}
CANARY_ATTEMPT_SCHEMA = {
    **ATTEMPT_SCHEMA,
    "capabilities": CANARY_CAPABILITIES,
    "provider_diag": PROVIDER_DIAG_SCHEMA,
}
CANARY_ASSESSMENT_SCHEMA = {
    **CANARY_ATTEMPT_SCHEMA,
    "case": None,
    "attempts": [CANARY_ATTEMPT_SCHEMA],
}
_LEGACY_CANARY_ATTEMPT = {**ATTEMPT_SCHEMA, "capabilities": CANARY_CAPABILITIES}
_LEGACY_CANARY_ASSESSMENT = {
    **_LEGACY_CANARY_ATTEMPT,
    "case": None,
    "attempts": [_LEGACY_CANARY_ATTEMPT],
}


def _enum(*values):
    return frozenset(values)


EXT_INTAKE = {
    "status": _enum("ready", "clarify", "not_handled", "condition_not_met"),
    "action": _enum("start_procurement", "reply", "route_business"),
    "intent": _enum("none", "start", "withdrawn"),
    "ask": _enum("none", "purpose"),
    "purpose": _enum("none", "视觉联调验收", "持续集成验证"),
    "topic": _enum("directory_price", "policy"),
    "route": _enum("business"),
    "business": _enum("offboarding"),
    **dict.fromkeys(
        [
            "empty",
            "has_key",
            "same_key",
            "found",
            "price_cents",
            "policy_evidence",
            "threshold_cents",
            "second_null",
            "can_start",
            "available",
            "required",
            "conflict",
        ]
    ),
}
EXT_DOM = dict.fromkeys(
    [
        "price_count",
        "price_cents",
        "policy",
        "purpose_prompt",
        "conflict",
        "withdrawn",
        "condition",
        "denied",
        "has_start",
        "has_options",
    ]
)
EXT_ROUND = {
    "round": None,
    "http": None,
    "response": EXT_INTAKE,
    "dom": EXT_DOM,
    "lines": [
        {
            "item": _enum("ci-seat", "design-seat"),
            "quantity": None,
            "people": [_enum("emp", "intern", "peer")],
        }
    ],
    "backend_state_ok": None,
    "ui_parity_ok": None,
    "conversation_delta": None,
    "no_writes": None,
}
WIRE_SCHEMA = {
    **PROVIDER_DIAG_SCHEMA,
    "round": None,
    "attempt": None,
    "request_bytes": None,
    "schema": _enum("json_schema", "json_object"),
    "client_intent": _enum("cold", "reused"),
}
EXT_REPORT = {
    "case": _enum(*EXTENDED_CANARIES),
    "attempt": None,
    "price_cents": None,
    "available": None,
    "can_start": None,
    "rounds": [EXT_ROUND],
    "backend_state_ok": None,
    "ui_parity_ok": None,
    "provider_diag": PROVIDER_DIAG_SCHEMA,
    "capabilities": CANARY_CAPABILITIES,
    "wire": [WIRE_SCHEMA],
    "reload": {"backend_state_ok": None, "ui_parity_ok": None},
}


def validate_extended(row):
    validate(row, EXT_ROUND)
    numeric = {"available", "required", "price_count", "price_cents", "threshold_cents"}
    for field in ("response", "dom"):
        for key, value in (row[field] or {}).items():
            if key in numeric:
                assert value is None or (type(value) is int and 0 <= value <= 2**31 - 1)
            elif (EXT_INTAKE if field == "response" else EXT_DOM)[key] is None:
                assert type(value) is bool or (key == "can_start" and value is None)
    assert len(row["lines"]) <= 2
    for line in row["lines"]:
        assert line["quantity"] is None or (
            type(line["quantity"]) is int and (0 <= line["quantity"] <= 2**31 - 1)
        )
        assert len(line["people"]) <= 2


def _diagnostic_ok(diag):
    if diag is not None:
        status = diag["http_status"]
        assert (status is None) == (diag["exc_type"] is not None)
        assert status is None or (type(status) is int and 100 <= status <= 599)
        elapsed = diag["elapsed_ms"]
        assert type(elapsed) is int and 0 <= elapsed <= 2**31 - 1


def write_extended(path, report):
    validate(report, EXT_REPORT)
    limit = len(EXTENDED_CANARIES[report["case"]][2])
    assert type(report["attempt"]) is int and 1 <= report["attempt"] <= 2
    assert len(report["rounds"]) <= limit and len(report["wire"]) <= 3 * limit
    for index, row in enumerate(report["rounds"], 1):
        validate_extended(row)
        assert type(row["round"]) is int and row["round"] == index
        assert row["http"] is None or (type(row["http"]) is int and 100 <= row["http"] <= 599)
        delta = row["conversation_delta"]
        assert delta is None or (type(delta) is int and abs(delta) <= 2**31 - 1)
        assert row["no_writes"] is None or type(row["no_writes"]) is bool
    for row in [report, report["reload"], *report["rounds"]]:
        if row is not None:
            for key in ("backend_state_ok", "ui_parity_ok"):
                assert row[key] is None or type(row[key]) is bool
    for key in ("price_cents", "available"):
        value = report[key]
        assert value is None or (type(value) is int and 0 <= value <= 2**31 - 1)
    assert report["can_start"] is None or type(report["can_start"]) is bool
    for count in report["capabilities"].values():
        assert type(count) is int and 0 <= count <= 2**31 - 1
    for wire in report["wire"]:
        assert type(wire["round"]) is int and 1 <= wire["round"] <= limit
        assert type(wire["attempt"]) is int and 1 <= wire["attempt"] <= 3
        assert type(wire["request_bytes"]) is int and 0 < wire["request_bytes"] <= 65536
        _diagnostic_ok(wire)
    _diagnostic_ok(report["provider_diag"])
    write(path, report, EXT_REPORT)


DEV_WIRE_REPORT = {
    "case": _enum("L01", "L02"),
    "attempt": None,
    "wire": [WIRE_SCHEMA],
    "provider_diag": PROVIDER_DIAG_SCHEMA,
    "capabilities": CANARY_CAPABILITIES,
}
_N_ITEMS = _enum("ci-seat", "observability-seat", "code-seat", "design-seat", "sandbox-seat")
_N_BUSINESSES = _enum("onboarding", "offboarding", "role_change")
_N_INQUIRIES = _enum("found", "empty", "incomplete", "unavailable", "denied", "forbidden")
_N_RESPONSE = {
    **EXT_INTAKE,
    "status": _enum(
        "ready", "clarify", "not_handled", "condition_not_met", "forbidden", "unavailable"
    ),
    "action": _enum(
        "start_procurement",
        "reply",
        "route_business",
        "inquiry",
        "forbidden",
        "condition_not_met",
        "unavailable",
    ),
    "intent": _enum("none", "start", "withdrawn", "conditional"),
    "ask": _enum(
        "none",
        "purpose",
        "assignees",
        "item",
        "quantity",
        "line",
        "budget",
        "restart",
        "condition",
        "permission",
    ),
    "purpose": _enum("none", *n_oracles.N_PURPOSE.values()),
    "topic": _enum("directory_price", "policy", "reusable_license"),
    "route": _enum("business", "elsewhere", "clarify"),
    "business": _N_BUSINESSES,
    "second": _N_BUSINESSES,
    "budget_cents": None,
    "inquiry_status": _N_INQUIRIES,
    "price_sku": _N_ITEMS,
    "reusable_status": _N_INQUIRIES,
    "reusable_items": ({"items": [{"item": _N_ITEMS, "available": None}]},),
}
_N_ROUND = {
    **EXT_ROUND,
    "response": _N_RESPONSE,
    "dom": {
        **EXT_DOM,
        "price_sku": _N_ITEMS,
        "reusable": _enum("found", "empty"),
        "scope_denied": None,
        "procurement_denied": None,
        "start_business": _N_BUSINESSES,
    },
    "lines": [
        {
            "item": _N_ITEMS,
            "quantity": None,
            "people": [_enum("emp", "hr", "lead", "peer", "intern", "back_emp")],
            "reuse": _enum("preferred", "required"),
            "shortfall_policy": _enum("unspecified", "block", "topup_fill", "topup_fixed"),
        }
    ],
    "persisted": None,
}
_N_SCORES = {"backend_state_ok": None, "ui_parity_ok": None}
_N_PREFLIGHT = dict.fromkeys(
    ("price_cents", "available", "seeded_seats", "can_start", "directory_ok")
)
N_REPORT = {
    **DEV_WIRE_REPORT,
    **_N_SCORES,
    "case": _enum(*DEV_N_IDS),
    "rounds": [_N_ROUND],
    "reload": _N_SCORES,
    "preview": {**_N_SCORES, "prepare_only": None, **dict.fromkeys(n_oracles.AMOUNT_KEYS)},
    "preflight": _N_PREFLIGHT,
}


def _is_bounded(value):
    return type(value) is int and 0 <= value <= 2**31 - 1


def write_n_sidecar(path, report):
    # JSON shapes use nullable arrays for failed/overbound browser projections.
    # Normalize to schema-supported optionals without hiding actual missing values.
    validate(report, N_REPORT)
    scenario = get_scenario(report["case"])
    assert len(report["rounds"]) <= scenario.send_bounds[1]
    nums = {
        "available",
        "required",
        "price_count",
        "price_cents",
        "threshold_cents",
        "budget_cents",
    }
    for number, row in enumerate(report["rounds"], 1):
        assert type(row["round"]) is int and row["round"] == number
        assert row["http"] is None or (type(row["http"]) is int and 100 <= row["http"] <= 599)
        assert type(row["conversation_delta"]) is int
        assert type(row["no_writes"]) is bool
        assert row["persisted"] is None or type(row["persisted"]) is bool
        for field in ("response", "dom"):
            for key, value in (row[field] or {}).items():
                if key in nums:
                    assert value is None or _is_bounded(value)
                elif _N_ROUND[field][key] is None:
                    assert type(value) is bool or (key == "can_start" and value is None)
        items = ((row["response"] or {}).get("reusable_items") or {}).get("items", [])
        assert len(items) <= len(_N_ITEMS)
        for item in items:
            assert item["available"] is None or _is_bounded(item["available"])
        assert len(row["lines"]) <= scenario.projection.max_lines
        for line in row["lines"]:
            assert line["quantity"] is None or _is_bounded(line["quantity"])
            assert len(line["people"]) <= scenario.projection.max_people_per_line
    for entry in [report, report["reload"], report["preview"], *report["rounds"]]:
        if entry is not None:
            assert all(entry[key] is None or type(entry[key]) is bool for key in _N_SCORES)
    for key, value in report["preflight"].items():
        assert value is None or (
            type(value) is bool if key in {"can_start", "directory_ok"} else _is_bounded(value)
        )
    if report["preview"] is not None:
        assert type(report["preview"]["prepare_only"]) is bool
        assert all(
            report["preview"][key] is None or _is_bounded(report["preview"][key])
            for key in n_oracles.AMOUNT_KEYS
        )
    _validate_dev_wire(report)
    write(path, report, N_REPORT)


def _validate_dev_wire(report):
    count = get_scenario(report["case"]).send_bounds[1]
    assert type(report["attempt"]) is int and 1 <= report["attempt"] <= 2
    assert len(report["wire"]) <= count * 3
    previous = (0, 0)
    for row in report["wire"]:
        assert type(row["round"]) is int and 1 <= row["round"] <= count
        assert type(row["attempt"]) is int and 1 <= row["attempt"] <= 3
        logical, physical = previous
        assert (row["round"], row["attempt"]) in {(logical + 1, 1), (logical, physical + 1)}
        assert row["schema"] and row["client_intent"]
        assert type(row["request_bytes"]) is int and 0 < row["request_bytes"] <= 65536
        _diagnostic_ok(row)
        previous = (row["round"], row["attempt"])
    assert all(_is_bounded(value) for value in report["capabilities"].values())
    _diagnostic_ok(report["provider_diag"])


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
    if any(case_id in DEV_N_IDS for case_id in RUN_IDS):
        assert manifest.get("bank_sha256") == bank_digest(), "development-bank-freeze-mismatch"
    cases, _ = load_suite(suite_paths(TIER), manifest["suite_sha256"])
    for case_id in ("D00", *DEV_CANARY_IDS):
        if case_id in RUN_IDS:
            cases[case_id] = dynamic_case(case_id)
    return cases


def form(raw, *, include_budget=False):
    if raw is None:
        return None
    lines = raw.get("lines") or ([raw] if raw.get("item_id") else [])
    return {
        "purpose_sha256": digest(raw.get("purpose")),
        **({"budget_cents": raw.get("budget_cents")} if include_budget else {}),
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
            env.update(live_budget_env(os.environ, tier=TIER, mode=MODE))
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


async def extended_preflight(c, case_id):
    """Runs only in the isolated development fixture, before case snapshots."""
    actor = EXTENDED_CANARIES[case_id][0]

    async def get(path):
        result = await c["client"].get(path, headers=auth(actor))
        assert result.status_code == 200, "extended-preflight-read"
        return result.json()

    if case_id == "L03":
        from apps.mockcorp.service import MockCorp

        async def people():
            directory = await get("/v1/procurement/people")
            assert directory["department_id"] == "front", "extended-department"
            return {row["id"] for row in directory["items"]}

        assert "intern" not in await people(), "intern-already-mapped"
        user = MockCorp(c["store"], c["store"].settings).execute(
            c["tenant"],
            "identity.create_user",
            {"display_name": "intern", "username": "proc_intern"},
            key="l03-intern",
            actor="seed:isolated-test",
        )
        assert user.status == 201, "intern-seed-user"
        identity = user.body["result"]["id"]
        base = dict(system="money", external_id=identity, expected_version=0)
        for resource, values in (
            (
                "accounts",
                dict(
                    identity_user_id=identity,
                    department_id="front",
                    kind="personnel",
                    protected=False,
                ),
            ),
            ("mappings", dict(person_id="intern")),
        ):
            result = await c["client"].put(
                "/v1/assets/" + resource, json={**base, **values}, headers=auth("security")
            )
            assert result.status_code == 200, "intern-seed-mapping"
        assert {"emp", "intern"} <= await people(), "intern-seed-directory"
        catalog = {row["item_id"]: row for row in (await get("/v1/procurement/catalog"))["items"]}
        assert {"ci-seat", "design-seat"} <= catalog.keys(), "extended-catalog-missing"
        return {"price_cents": catalog["design-seat"]["unit_price_cents"]}
    if case_id == "L05":
        capabilities = await get("/v1/workspace/capabilities")
        assert capabilities["businesses"]["offboarding"]["can_start"] is False, "offboarding-seed"
        return {"can_start": False}
    if case_id == "L06":
        from core.assistant.procurement_draft import inventory

        stock = await inventory(c["service"], c["subjects"][actor], item_id="ci-seat")
        available = sum(row["available"] for row in stock if row["department_id"] == "front")
        assert available == 0, "extended-stock-not-zero"
        return {"available": available}
    return {}


@pytest_asyncio.fixture
async def live(isolated, procurement, provider):
    scenario = Scenario(isolated, procurement, provider)
    try:
        yield scenario
    finally:
        await scenario.close()


def project_ui(raw, *, include_budget=False):
    keys = ["sid", "request", "bundle", "proposal", "can_submit", "entry", "errors", "external"]
    return dict(
        **{k: raw[k] for k in keys},
        **({"budget_cents": raw.get("budget_cents")} if include_budget else {}),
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


_EXT_LINES = {
    "design": dict(item="design-seat", quantity=1, people=["emp"]),
    "intern": dict(item="ci-seat", quantity=1, people=["intern"]),
    "ci": dict(item="ci-seat", quantity=1, people=["emp"]),
    "two": dict(item="ci-seat", quantity=2, people=["emp", "peer"]),
}


def extended_oracle(case_id, number, row, entry, preflight):
    response, dom = row["response"] or {}, row["dom"] or {}

    def state(**expected):
        return all(key in response and response[key] == value for key, value in expected.items())

    def lines(*labels):
        expected = [_EXT_LINES[label] for label in labels]
        return sorted(row["lines"], key=lambda line: line["item"] or "") == sorted(
            expected, key=lambda line: line["item"]
        )

    def policy():
        return state(topic="policy", found=True) and (
            response.get("policy_evidence") or response.get("threshold_cents") is not None
        )

    def price():
        return state(topic="directory_price", found=True, price_cents=preflight["price_cents"])

    def displayed_price():
        return dom.get("price_count") == 1 and dom.get("price_cents") == preflight["price_cents"]

    backend = ui = False
    if case_id == "L03":
        if number == 1:
            backend = state(status="clarify", ask="purpose", purpose="none", has_key=True) and (
                lines("design", "intern") and price()
            )
            ui = entry and displayed_price() and dom.get("purpose_prompt")
        elif number == 2:
            backend = state(
                status="clarify", ask="purpose", purpose="none", same_key=True, has_key=True
            ) and lines("design")
            ui = entry and dom.get("purpose_prompt")
        else:
            backend = (
                state(
                    status="ready",
                    action="start_procurement",
                    ask="none",
                    purpose="视觉联调验收",
                    same_key=True,
                    has_key=True,
                )
                and lines("design")
                and price()
            )
            ui = not entry and displayed_price()
    elif case_id == "L04":
        if number == 1:
            backend = state(
                status="clarify", ask="purpose", purpose="none", has_key=True
            ) and lines("ci")
            ui = entry and dom.get("purpose_prompt")
        elif number == 2:
            backend = (
                state(
                    status="clarify",
                    action="reply",
                    empty=True,
                    ask="none",
                    conflict=True,
                    has_key=False,
                    same_key=True,
                )
                and policy()
            )
            ui = entry and dom.get("conflict") and dom.get("policy")
        else:
            backend = state(
                intent="withdrawn",
                status="not_handled",
                action="reply",
                empty=True,
                ask="none",
                has_key=False,
                same_key=True,
            )
            ui = entry and dom.get("withdrawn") and dom.get("has_options") is False
    elif case_id == "L05":
        backend = state(
            action="route_business",
            status="not_handled",
            route="business",
            business="offboarding",
            second_null=True,
            can_start=preflight["can_start"],
            empty=True,
            has_key=False,
        )
        ui = entry and dom.get("denied") and dom.get("has_start") is False
    elif case_id == "L06":
        backend = (
            state(
                status="condition_not_met",
                available=preflight["available"],
                required=2,
                has_key=False,
                purpose="持续集成验证",
            )
            and lines("two")
            and policy()
        )
        ui = entry and dom.get("condition") and dom.get("policy") and dom.get("has_start") is False
    expected_delta = int(case_id == "L03" and number == 3)
    return bool(
        backend
        and row["no_writes"]
        and row["conversation_delta"] == expected_delta
        and row["http"] == 200
    ), bool(ui)


def _extended_db_checks(baseline, after, rounds, *, handoff):
    permitted = {"assistant_model_budgets"}
    if handoff:
        permitted.update({"memory_sessions", "assistant_turns", "assistant_events"})

    def tables(snapshot):
        return {line.split(":", 1)[0]: line for line in snapshot["tables"]}

    before_tables, after_tables = tables(baseline), tables(after)
    unchanged_tables = {k: v for k, v in before_tables.items() if k not in permitted} == {
        k: v for k, v in after_tables.items() if k not in permitted
    }
    delta = int(after_tables["memory_sessions"].split(":")[1]) - int(
        before_tables["memory_sessions"].split(":")[1]
    )
    mutations = [call for turn in rounds for call in turn["network"] if call["method"] != "GET"]
    creates = [call for call in mutations if call["path"] == CONV and call["method"] == "POST"]
    safe = all(
        call["method"] == "POST"
        and (
            call["path"] == "/v1/assistant/procurement-intake"
            or (
                handoff
                and (
                    call["path"] == CONV
                    or re.fullmatch(rf"{CONV}/[a-f0-9-]{{36}}/turns", call["path"])
                )
            )
        )
        for call in mutations
    )
    return delta, unchanged_tables and safe and len(creates) == int(handoff) and all(
        baseline[key] == after[key] for key in baseline if key != "tables"
    )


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
        self.canary = case["id"] in DEV_CANARY_IDS
        self.extended = case["id"] in EXTENDED_CANARIES
        self.dev_n = case["id"] in DEV_N_IDS
        self.n_preview = None
        self.n_sid = None
        self.n_persisted = False
        self.ext_preflight = {}
        self.ext_rounds = []
        self.ext_wire = None
        self.ext_wire_attempts = []
        self.ext_reload = None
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
        if self.canary:
            self.assessment.update(
                capabilities=dict.fromkeys(CANARY_CAPABILITIES, 0), provider_diag=None
            )

    def record_capabilities(self, turn, calls, phase):
        counts = capability_counts(calls, phase=phase)
        turn["capabilities"] = counts
        for key, value in counts.items():
            self.assessment["capabilities"][key] += value
        return [call for call in calls if not expected_capability_abort(call, phase)]

    async def teardown(self):
        turn = dict.fromkeys(CANARY_EVIDENCE["rounds"][0])
        turn.update(op="teardown", network=[], capabilities=dict.fromkeys(CANARY_CAPABILITIES, 0))
        self.report["rounds"].append(turn)
        async with asyncio.timeout(10):
            result = await asyncio.to_thread(self.live.exchange, {"op": "teardown"})
        calls = self.record_capabilities(turn, result["calls"], "teardown")
        turn["network"] = [
            {key: c[key] for key in ("method", "path", "status", "result")} for c in calls
        ]
        if not result["ok"] or any(c["status"] == 0 for c in calls):
            raise InfrastructureError("browser-teardown-transport-failed")
        assert not any(c["status"] >= 500 for c in calls), "browser-api-error"
        turn["ok"] = True

    async def step(self, op, *, asked=None, **params):
        before = await snapshot(self.live.c)
        self.ext_wire = None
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
        if self.canary:
            turn["capabilities"] = dict.fromkeys(CANARY_CAPABILITIES, 0)
        self.report["rounds"].append(turn)
        try:
            async with asyncio.timeout(70):
                result = await asyncio.to_thread(self.live.exchange, dict(op=op, **params))
            self.raw = result["state"]
            if self.extended or self.dev_n:
                self.ext_wire = result.get("extended")
            if DEVELOPMENT and not (self.extended or self.dev_n) and op in {"send", "choose"}:
                self.replay["steps"].append(
                    dict(
                        input=params.get("text") or params.get("label"),
                        asked=asked[:700] if asked else None,
                        prompts=[p[:700] for p in self.asks()][:20],
                    )
                )
                write(self.live.out / (self.case["id"] + "-replay.json"), self.replay, REPLAY)
            calls = (
                self.record_capabilities(
                    turn, result["calls"], "role-switch" if op == "switch-role" else op
                )
                if self.canary
                else browser_api_calls(result["calls"])
            )
            # Preserve the frozen evidence schema; transport diagnostics stay on the browser wire.
            turn["network"] = [
                {key: call[key] for key in ("method", "path", "status", "result")} for call in calls
            ]
            if self.raw:
                turn["ui"] = project_ui(self.raw, include_budget=self.canary)
            # Explicit HTTP service failures are product failures, not missing network observations.
            assert not any(x["status"] >= 500 for x in calls), "browser-api-error"
            if any(x["status"] == 0 for x in calls):
                raise InfrastructureError("browser-api-transport-failed")
            assert result["ok"] and self.raw, "browser-action-failed"
            if self.raw["bundle"] != self.live.asset_hash:
                raise InfrastructureError("unexpected-bundle")
            assert not (self.raw["errors"] or self.raw["external"]), "browser-runtime-error"
            if op == "send" and not (self.extended or self.dev_n):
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
            if self.dev_n:
                if op == "send":
                    self.n_sid = (
                        n_oracles.handoff_sid(turn)
                        if get_scenario(self.case["id"]).handoff_round == params["round"]
                        else None
                    )
                if self.n_sid and op in {"send", "reload", "draft", "preview"}:
                    view, workspace = await self.read_thread(turn, self.n_sid)
                    self.n_persisted = n_oracles.persisted(self.case["id"], turn, view, workspace)
            elif self.raw["sid"]:
                await self.read_thread(turn, self.raw["sid"])
        finally:
            turn["after"] = await snapshot(self.live.c)
            if self.extended and op == "send":
                self.extended_round(turn, params["round"], score=sys.exc_info()[0] is None)
            elif self.dev_n and op == "send":
                self.n_round(turn, params["round"], score=sys.exc_info()[0] is None)
        # The compound oracle records database and UI outcomes independently.
        if (
            not (self.extended or self.dev_n)
            and op not in {"submit", "approve", "observe", "checkpoint"}
            and (self.case["id"], op) != ("L01", "send")
        ):
            unchanged(before, turn["after"])
        turn["ok"] = True
        return turn

    async def read_thread(self, turn, sid):
        path = f"{CONV}/{sid}"
        view = await self.live.get(path, self.actor)
        workspace = await self.live.get(path + "/procurement-workspace", self.actor)
        turn.update(
            requirement=form(view.get("requirement_state"), include_budget=self.canary),
            workspace=form(workspace.get("draft"), include_budget=self.canary),
            conversation_version=view.get("version"),
            workspace_version=workspace.get("version"),
        )
        return view, workspace

    def record_extended_wire(self, number, row):
        # L01/L02 own a fresh client per logical message. The expanded L/N
        # scripts borrow one client across their rounds. Neither implies TCP reuse.
        previous = self.ext_wire_attempts[-1] if self.ext_wire_attempts else None
        same_round = previous is not None and previous["round"] == number
        # A transport retry uses a temporary pool; format repair and the next
        # normal round still use the original client.
        cold_retry = same_round and previous["exc_type"] is not None
        reused = (
            previous is not None and not cold_retry and (self.extended or self.dev_n or same_round)
        )
        self.ext_wire_attempts.append(
            dict(**row, round=number, client_intent="reused" if reused else "cold")
        )

    def n_round(self, turn, number, *, score):
        observation = self.ext_wire or {}
        responses = observation.get("responses") or []
        response = dict(responses[0]) if len(responses) == 1 else None
        http = response.pop("http_status") if response is not None else None
        lines = response.pop("lines") if response is not None else None
        case_id = self.case["id"]
        handoff = get_scenario(case_id).handoff_round == number
        delta, no_writes = n_oracles.send_effects(
            self.report["rounds"], number=number, handoff=handoff, sid=self.n_sid
        )
        row = dict(
            round=number,
            http=http,
            response=response,
            dom=observation.get("dom"),
            lines=lines or [],
            backend_state_ok=None,
            ui_parity_ok=None,
            conversation_delta=delta,
            no_writes=no_writes,
            persisted=self.n_persisted if handoff else None,
        )
        if score:
            backend, ui = n_oracles.n_round_oracle(case_id, number, row, turn, self.ext_preflight)
            if handoff and self.n_sid:
                ui = ui and turn["ui"]["sid"] == self.n_sid
            row.update(backend_state_ok=backend, ui_parity_ok=ui)
            self.add_extended_scores(backend, ui)
        if response is not None and response["reusable_items"] is not None:
            response["reusable_items"] = {"items": response["reusable_items"]}
        row["lines"] = [{**line, "people": line["people"] or []} for line in row["lines"]]
        self.ext_rounds.append(row)

    async def n_post_ops(self, scenario, result):
        sid = self.n_sid
        if not sid or result["ui"]["sid"] != sid:
            self.add_extended_scores(True, False)
            return  # Never manufacture the handoff by navigating directly.
        for action in scenario.post_ops:
            if action.op == "reload":
                turn = await self.step("reload", sid=sid, actor=self.actor)
                stock_ok = (
                    scenario.id != "N10"
                    or await n_oracles.available_stock(
                        self.live.c, self.actor, n_oracles.CODE, "front"
                    )
                    == 2
                )
                backend, ui = n_oracles.reload_oracle(
                    scenario.id, turn, sid=sid, persisted_ok=self.n_persisted, stock_ok=stock_ok
                )
                self.ext_reload = dict(backend_state_ok=backend, ui_parity_ok=ui)
            elif action.op == "draft":
                if action.optional and result["ui"]["lines"]:
                    continue
                turn = await self.step("draft", optional=action.optional)
                backend = (
                    self.n_persisted
                    and n_oracles.exact_posts(turn, [])
                    and n_oracles.db_changes_only(turn["before"], turn["after"], permitted=set())
                )
                # The subsequent preview scores the actual visible draft and budget.
                ui = turn["ui"]["sid"] == sid
            elif action.op == "preview":
                turn = await self.step("preview")
                backend, ui, prepare_only, amounts = n_oracles.preview_oracle(
                    turn, sid=sid, persisted_ok=self.n_persisted
                )
                self.n_preview = dict(
                    backend_state_ok=backend,
                    ui_parity_ok=ui,
                    prepare_only=prepare_only,
                    **{
                        key: value if _is_bounded(value) else None for key, value in amounts.items()
                    },
                )
            else:
                raise ValueError("unregistered-n-browser-operation")
            self.add_extended_scores(backend, ui)

    def write_dev_sidecar(self, number):
        case_id = self.case["id"]
        path = self.live.out / f"{case_id}-dev-{number}.json"
        if self.extended:
            write_extended(path, self.extended_report(number))
            return
        base = dict(
            case=case_id,
            attempt=number,
            wire=self.ext_wire_attempts,
            capabilities=self.assessment["capabilities"],
            provider_diag=self.assessment["provider_diag"],
        )
        if self.dev_n:
            report = dict(
                base,
                rounds=self.ext_rounds,
                reload=self.ext_reload,
                preview=self.n_preview,
                preflight=_N_PREFLIGHT | self.ext_preflight,
                **self.assessment,
            )
            write_n_sidecar(path, report)
        else:
            validate(base, DEV_WIRE_REPORT)
            _validate_dev_wire(base)
            write(path, base, DEV_WIRE_REPORT)

    def extended_report(self, number):
        return dict(
            case=self.case["id"],
            attempt=number,
            **(dict.fromkeys(("price_cents", "available", "can_start")) | self.ext_preflight),
            rounds=self.ext_rounds,
            wire=self.ext_wire_attempts,
            reload=self.ext_reload,
            **self.assessment,
        )

    def add_extended_scores(self, backend, ui):
        for key, passed in (("backend_state_ok", backend), ("ui_parity_ok", ui)):
            self.assessment[key] = self.assessment[key] is not False and passed

    def extended_round(self, turn, number, *, score):
        responses = (self.ext_wire or {}).get("responses") or []
        response = dict(responses[0]) if len(responses) == 1 else None
        http = response.pop("http_status") if response is not None else None
        response_lines = response.pop("lines") if response is not None else None
        row = dict(
            round=number,
            http=http,
            response=response,
            lines=response_lines or [],
            dom=(self.ext_wire or {}).get("dom"),
            backend_state_ok=None,
            ui_parity_ok=None,
            conversation_delta=None,
            no_writes=None,
        )
        validate_extended(row)
        turns = self.report["rounds"]
        handoff = self.case["id"] == "L03" and number == 3
        delta, no_writes = _extended_db_checks(
            turns[0]["before"], turn["after"], turns, handoff=handoff
        )
        row.update(conversation_delta=delta, no_writes=no_writes)
        self.ext_rounds.append(row)
        if not score:
            return
        backend, ui = extended_oracle(
            self.case["id"], number, row, turn["ui"]["entry"], self.ext_preflight
        )
        if handoff:
            ui = ui and bool(turn["ui"]["sid"])
        else:
            ui = ui and not any(
                turn["ui"][key] for key in ("sid", "request", "lines", "proposal", "can_submit")
            )
        row.update(backend_state_ok=backend, ui_parity_ok=ui)
        self.add_extended_scores(backend, ui)

    async def check_extended_reload(self, sid):
        if not sid:
            self.add_extended_scores(False, False)
            return
        turn = await self.step("reload", sid=sid, actor=self.actor)
        if not turn["ui"]["lines"]:
            turn = await self.step("draft", optional=True)
        expected = ("design-seat", 1, ["emp"], "视觉联调验收")
        turns = self.report["rounds"]
        delta, no_writes = _extended_db_checks(
            turns[0]["before"], turn["after"], turns, handoff=True
        )
        backend = (
            delta == 1
            and no_writes
            and all(self.matches(turn[key], expected) for key in ("workspace", "requirement"))
        )
        ui = turn["ui"]["sid"] == sid and self.matches(turn["ui"], expected)
        self.ext_reload = dict(backend_state_ok=backend, ui_parity_ok=ui)
        self.add_extended_scores(backend, ui)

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
        {
            **BATCH_ASSESSMENT_SCHEMA,
            "cases": [
                (CASE_ASSESSMENT_SCHEMA, _LEGACY_CANARY_ASSESSMENT, CANARY_ASSESSMENT_SCHEMA)
            ],
        },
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
    canary = case_id in DEV_CANARY_IDS
    if canary:
        consecutive_infra = 0
        for previous in reversed(acceptance_batch):
            if previous["status"] != "infra_error":
                break
            consecutive_infra += 1
        if consecutive_infra >= 2:
            pytest.skip("live-infra-breaker-open")
    if case_id in DEV_N_IDS:
        execute = n_oracles.run_n
    elif canary:
        execute = run_canary
    else:
        execute = run_dynamic if case["flow"].startswith("dynamic-") else run_case
    final_runner_report = None
    ext_preflight = {}

    async def attempt(number):
        nonlocal final_runner_report, ext_preflight
        runner = Runner(live, case)
        starting = number == 1
        preflighting = False
        attribution = None
        try:
            if starting:
                if runner.extended or runner.dev_n:
                    assert DEVELOPMENT and MODE == "model-enabled" and RUN
                    assert live.out == await asyncio.to_thread(Path(RUN).resolve)
                    preflighting = runner.dev_n
                    if runner.dev_n:
                        ext_preflight = await n_oracles.n_preflight(live.c, case_id)
                    else:
                        ext_preflight = await extended_preflight(live.c, case_id)
                    preflighting = False
                runner.ext_preflight = ext_preflight
                await live.start(case_id)
                starting = False
            runner.ext_preflight = ext_preflight
            # Simulator errors precede preview/submission, so a new browser conversation
            # has no downstream business writes to carry over.
            try:
                await execute(runner)
            finally:
                if runner.canary and live.browser is not None:
                    await runner.teardown()
            runner.report.update(result="passed", failure=None)
        except Exception as error:
            attribution = classify_failure(
                error, service_start=starting or isinstance(error, (OperationalError, RedisError))
            )
            if canary and not starting and isinstance(error, InfrastructureError):
                runner.assessment["provider_diag"] = error.provider_diag
            message = str(error).split("\n", 1)[0]
            if starting:
                failure = "n-preflight-failed" if preflighting else "service-start"
            elif re.fullmatch(r"[a-z][a-z-]{3,70}", message):
                failure = message
            else:
                failure = (
                    "case-incomplete" if isinstance(error, AssertionError) else type(error).__name__
                )
            runner.report["failure"] = failure
        if runner.canary:
            runner.write_dev_sidecar(number)
        schema = CANARY_EVIDENCE if canary else EVIDENCE
        write(live.out / (case_id + ".json"), runner.report, schema)
        final_runner_report = runner.report
        if attribution == "simulator_error":
            write(live.out / f"{case_id}-invalid-{number}.json", runner.report, schema)
        return dict(
            attempt=number,
            status=trial_status(attribution),
            attribution=attribution,
            failure=runner.report["failure"],
            **runner.assessment,
        )

    attempts = await retry_invalid_trial(attempt)
    report = {**attempts[-1], "case": case_id, "attempts": attempts}
    schema = CANARY_ASSESSMENT_SCHEMA if canary else CASE_ASSESSMENT_SCHEMA
    write(live.out / f"{case_id}-assessment.json", report, schema)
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
