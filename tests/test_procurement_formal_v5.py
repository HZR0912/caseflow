import json
import subprocess
import sys
from collections import Counter
from copy import deepcopy
from decimal import Decimal
from types import SimpleNamespace

import pytest
from core.errors import ApprovalError
from scripts import procurement_conversation_acceptance as acceptance
from scripts import procurement_conversation_acceptance_evidence as evidence
from scripts import procurement_conversation_acceptance_tester as tester
from scripts.procurement_formal_budget import journal, reserve

from tests import procurement_conversation_acceptance as scenarios

TIER = "formal-v5"
H_IDS = [f"H{n:02}" for n in range(1, 13)]


def test_v5_plans_only_full_model_enabled_suite_and_preserves_thresholds():
    ids = acceptance.planned_ids(TIER, "model-enabled", [])
    assert ids == acceptance.CORE_IDS + H_IDS
    for mode, selected in (("rules-only", []), ("model-enabled", ["H01"])):
        with pytest.raises(ValueError, match="formal-requires-full-live-suite"):
            acceptance.planned_ids(TIER, mode, selected)

    def verdict(**overrides):
        statuses = {**dict.fromkeys(ids, "passed"), **overrides}
        return acceptance.resolve_formal(
            statuses, unchanged=True, exit_code=0, retained_ids=acceptance.FORMAL_IDS[TIER]
        )["verdict"]

    assert verdict(H03="soft-failure") == "passed"
    assert verdict(H03="soft-failure", H04="soft-failure") == "failed-threshold"
    assert verdict(C02="soft-failure") == "failed-threshold"
    assert verdict(H11="hard-failure") == "failed-hard"


def test_v5_bank_is_frozen_and_distinct_from_d00_and_d_e_f_g(tmp_path):
    paths = acceptance.suite_paths(TIER)
    assert set(paths) == {"core", "retained_v5"}
    fixture = json.loads(paths["retained_v5"].read_bytes())
    assert [case["id"] for case in fixture] == H_IDS
    assert all(acceptance.valid_retained_case(case) for case in fixture)
    assert Counter(case["flow"] for case in fixture) == {
        "dynamic-draft": 5,
        "dynamic-inquiry": 3,
        "dynamic-budget": 2,
        "dynamic-permission": 2,
    }
    core = tmp_path / "core.json"
    core.write_text(json.dumps([{"id": case_id} for case_id in acceptance.CORE_IDS]))
    paths["core"] = core
    cases, hashes = acceptance.load_suite(paths)
    assert list(cases) == acceptance.CORE_IDS + H_IDS
    assert acceptance.load_suite(paths, hashes)[1] == hashes
    with pytest.raises(ValueError, match="suite-drift"):
        acceptance.load_suite(paths, {**hashes, "retained_v5": "changed"})

    prior = [tester.dynamic_case(case_id) for case_id in ["D00", *acceptance.RETAINED_IDS]]
    for version in ("v2", "v3", "v4"):
        path = acceptance.suite_paths(f"formal-{version}")[f"retained_{version}"]
        prior.extend(json.loads(path.read_bytes()))

    def purposes(cases):
        return {case["expect"][3] for case in cases if case["expect"] is not None}

    goals = {case["goal"] for case in fixture}
    assert len(goals) == 12 and goals.isdisjoint(case["goal"] for case in prior)
    assert len(purposes(fixture)) == 7 and purposes(fixture).isdisjoint(purposes(prior))


def test_v5_lock_and_budget_are_independent_and_single_use(tmp_path):
    protected = {}
    for tier in ("formal", "formal-v2", "formal-v3", "formal-v4"):
        for path in acceptance.formal_artifact_paths(tier, area=tmp_path):
            if path:
                protected[path] = tier.encode()
                path.write_bytes(protected[path])
    claim, ledger = acceptance.formal_artifact_paths(TIER, area=tmp_path)
    assert (claim.name, ledger.name) == (
        "formal-v5-retained-live.claim.json",
        "formal-v5-budget.json",
    )
    acceptance.claim_formal(claim, "manifest-v5", {"retained_v5": "suite-v5"})
    journal(ledger).update(claim=True)
    saved_claim, saved_budget = claim.read_bytes(), ledger.read_bytes()
    with pytest.raises(SystemExit, match="already claimed"):
        acceptance.claim_formal(claim, "different", {})
    with pytest.raises(ApprovalError, match="smoke_batch_already_launched"):
        journal(ledger).update(claim=True)
    assert (claim.read_bytes(), ledger.read_bytes()) == (saved_claim, saved_budget)
    assert all(path.read_bytes() == payload for path, payload in protected.items())


@pytest.mark.parametrize(("amount", "n"), [("0.008", 150), ("0.06", 25)])
def test_v5_budget_caps_calls_total_and_each_round(tmp_path, amount, n):
    ledger = acceptance.formal_artifact_paths(TIER, area=tmp_path)[1]
    journal(ledger).update(claim=True)
    with pytest.raises(ApprovalError, match="formal_round_reservation_exceeded"):
        reserve(ledger, "0.06000001")
    for _ in range(n):
        reserve(ledger, amount)
    with pytest.raises(ApprovalError, match="smoke_budget_exhausted"):
        reserve(ledger, amount)
    saved = json.loads(ledger.read_bytes())
    assert saved["budget_id"] == "procurement-formal-v5"
    assert (saved["cap_usd"], saved["max_calls"], saved["calls"]) == ("1.50", 150, n)
    assert Decimal(saved["reserved_usd"]) == n * Decimal(amount)


def test_v5_api_child_receives_bounded_settings(monkeypatch, tmp_path):
    monkeypatch.setattr(scenarios, "TIER", TIER)
    monkeypatch.setenv("DATABASE_URL", "postgresql://127.0.0.1/unused")
    ledger = acceptance.formal_artifact_paths(TIER, area=tmp_path)[1]
    monkeypatch.setenv("CASEFLOW_FORMAL_BUDGET", str(ledger))
    monkeypatch.setenv("PLANNING_PROVIDERS", "[]")
    monkeypatch.setenv("ASSISTANT_BUDGET_UNLIMITED", "true")
    secret = SimpleNamespace(get_secret_value=lambda: "synthetic")
    config = SimpleNamespace(
        opa_url="http://127.0.0.1:1",
        auth_credentials=[],
        execution_encryption_key=secret,
        provider_grant_secret=secret,
        provider_service_identity=secret,
    )
    instance = object.__new__(scenarios.Scenario)
    instance.c = {"holder": [config]}
    instance.out, instance.supplier, instance.queue = tmp_path, None, "synthetic"
    instance.processes = []
    instance.provider = SimpleNamespace(
        model_dump=lambda **_: {"model": "gpt-6.2-sol", "base_url": "https://example.invalid"},
        api_key=secret,
    )
    expected = {
        "ASSISTANT_BUDGET_ID": "procurement-formal-v5",
        "ASSISTANT_BUDGET_USD": "1.50",
        "ASSISTANT_ROUND_USD": "0.06",
        "ASSISTANT_BUDGET_UNLIMITED": "false",
        "CASEFLOW_FORMAL_BUDGET": str(ledger),
    }
    popen = subprocess.Popen

    def env_probe(argv, **kwargs):
        assert argv[1:3] == ["-m", "scripts.procurement_conversation_acceptance_services"]
        # Run a real child with the launch environment, but no service/provider code.
        kwargs["stdout"] = subprocess.PIPE
        return popen(
            [
                sys.executable,
                "-c",
                "import json, os, sys; print(json.dumps({k: os.getenv(k) for k in sys.argv[1:]}))",
                *expected,
            ],
            **kwargs,
        )

    monkeypatch.setattr(subprocess, "Popen", env_probe)
    for service in ("api", "worker"):
        with instance.start_service(service) as child:
            stdout, _ = child.communicate(timeout=10)
        assert child.returncode == 0
        assert json.loads(stdout) == (expected if service == "api" else dict.fromkeys(expected))


@pytest.mark.parametrize(
    ("corruption", "prompt", "failure"),
    [
        ("quantity", None, "existing-line-overwritten"),
        ("people", None, "existing-line-overwritten"),
        ("purpose", None, "existing-line-overwritten"),
        ("missing", None, "existing-line-overwritten"),
        (None, None, "append-no-visible-prompt"),
        (None, "请选择追加商品", None),
    ],
)
async def test_c02_checks_original_saved_line_before_prompt(corruption, prompt, failure):
    expected = dict(item="ci-seat", quantity=2, people=["emp", "hr"], purpose="连通性校验")
    original = dict(
        purpose_sha256=evidence.digest(expected["purpose"]),
        lines=[{key: expected[key] for key in ("item", "quantity", "people")}],
    )
    changed = deepcopy(original)
    if corruption == "quantity":
        changed["lines"][0]["quantity"] = 3
    elif corruption == "people":
        changed["lines"][0]["people"] = ["emp"]
    elif corruption == "purpose":
        changed["purpose_sha256"] = evidence.digest("别的用途")
    elif corruption == "missing":
        changed["lines"] = []
    appended = deepcopy(original)
    appended["lines"].append(dict(item="design-seat", quantity=1, people=["emp"]))

    class Runner:
        actor = "lead"

        def __init__(self):
            self.case = dict(
                id="C02",
                flow="append",
                text="起草",
                change="追加",
                expect={**expected, "second": "design-seat"},
            )
            self.raw = {"local": [{"choices": ["设计软件"]}]}

        async def fill_missing(self, expected):
            return None

        async def step(self, op, **params):
            if params.get("text") == "追加":
                return dict(workspace=changed, requirement=original, ui=None)
            facts = appended if op == "choose" else original
            return dict(workspace=facts, requirement=facts, ui=facts)

        def asks(self):
            assert corruption is None, "prompt was checked before saved facts"
            return [prompt] if prompt else []

    if failure:
        with pytest.raises(AssertionError, match=rf"^{failure}(?:\n|$)"):
            await scenarios.run_case(Runner())
    else:
        await scenarios.run_case(Runner())


def price_report(path="procurement-intake"):
    ui = {**dict.fromkeys(evidence.UI), "lines": [], "signals": [], "prompts_sha256": []}
    before = {
        **dict.fromkeys(evidence.DB, 0),
        "supplier_sha256": "synthetic",
        "orders": [],
        "requests": [],
        "delivered_people": [],
        "tables": [
            "assistant_proposals:0:hash",
            "assistant_turns:0:hash",
            "memory_sessions:0:hash",
            "assistant_model_budgets:0:hash",
        ],
    }
    after = deepcopy(before)
    after["tables"][-1] = "assistant_model_budgets:1:new-hash"
    unified = path == "procurement-intake"
    result = {
        **evidence.RESULT,
        "status": "not_handled" if unified else "found",
        "action": "inquiry" if unified else None,
        "inquiry": {"topic": "directory_price", "status": "found", "next_action": "none"},
    }
    call = dict(method="POST", path=f"/v1/assistant/{path}", status=200, result=result)
    turn = {
        **dict.fromkeys(evidence.EVIDENCE["rounds"][0]),
        "op": "send",
        "ok": True,
        "before": before,
        "after": after,
        "ui": ui,
        "network": [call],
    }
    return dict(
        case="H03",
        flow="dynamic-inquiry",
        actor="lead",
        result="failed",
        failure="read-only-price-not-visible",
        rounds=[turn],
    )


@pytest.mark.parametrize("path", ["procurement-intake", "inquiries"])
def test_observed_price_failure_soft_with_either_read_only_endpoint(tmp_path, path):
    report = price_report(path)
    evidence.write(tmp_path / "H03.json", report)
    assert acceptance.evidence_verdicts(tmp_path, ["H03"], formal=True) == {"H03": "soft-failure"}


@pytest.mark.parametrize(
    "bad",
    [
        "denied",
        "forbidden",
        "chitchat",
        "routing",
        "missing",
        "policy",
        "needs-action",
        "quote",
        "conversation",
        "draft",
        "previous-only",
        "conflicting-refusal",
    ],
)
def test_inquiry_cannot_be_soft_without_exact_read_only_price_evidence(bad):
    report = price_report()
    turn = report["rounds"][0]
    call = turn["network"][0]
    result = call["result"]
    if bad in {"denied", "forbidden"}:
        result["inquiry"]["status"] = bad
    elif bad == "chitchat":
        result["action"] = "reply"
    elif bad == "routing":
        call["path"] = "/v1/assistant/routing"
    elif bad == "missing":
        call["result"] = None
    elif bad == "policy":
        result["inquiry"]["topic"] = "policy"
    elif bad == "needs-action":
        result["inquiry"]["next_action"] = "ask"
    elif bad == "quote":
        turn["after"]["quotes"] = 1
    elif bad == "conversation":
        turn["after"]["tables"][2] = "memory_sessions:1:changed"
    elif bad == "draft":
        turn["workspace"] = dict(purpose_sha256="digest", lines=[])
    elif bad == "conflicting-refusal":
        turn["network"].append({**call, "status": 403, "result": None})
    else:
        report["rounds"].append({**deepcopy(turn), "network": []})
    assert acceptance.failure_category(report) == "needs-review"


def test_browser_projects_only_whitelisted_inquiry_data_and_keeps_legacy_readable():
    source = """
import { projectAssistantResult } from './scripts/procurement_conversation_acceptance_browser.mjs';
const path = '/v1/assistant/procurement-intake';
const inquiry = {topic:'directory_price', status:'found', next_action:'none', items:['discard']};
const result = projectAssistantResult(path, {status:'not_handled', action:'inquiry', inquiry});
const rejected = projectAssistantResult(path, {
  action:'arbitrary', inquiry:{...inquiry, topic:'raw'},
});
console.log(JSON.stringify({result, rejected}));
"""
    output = subprocess.check_output(
        ["node", "--input-type=module", "-e", source],
        cwd=acceptance.ROOT,
        env=acceptance.operating_env(),
        timeout=15,
    )
    projected = json.loads(output)
    call = dict(
        method="POST",
        path="/v1/assistant/procurement-intake",
        status=200,
        result=projected["result"],
    )
    evidence.validate(call, evidence.CALL)
    assert call["result"]["inquiry"] == dict(
        topic="directory_price", status="found", next_action="none"
    )
    assert (
        projected["rejected"]["action"] is None
        and projected["rejected"]["inquiry"]["topic"] is None
    )
    with pytest.raises(AssertionError):
        call["result"]["inquiry"]["extra"] = "raw"
        evidence.validate(call, evidence.CALL)
    for field, bad in (("topic", "random"), ("status", 123), ("next_action", "confirm")):
        call = deepcopy(price_report()["rounds"][0]["network"][0])
        call["result"]["inquiry"][field] = bad
        with pytest.raises(AssertionError, match="Non-whitelisted"):
            evidence.validate(call, evidence.CALL)
    evidence.validate({**call, "result": evidence.RESULT}, evidence.CALL)


@pytest.mark.parametrize("text", ["2", "emp, hr", "emp、hr"])
def test_short_slots_require_a_prior_turn_and_visible_new_prompt(text):
    assert tester.message_text({"text": text}, ["请补充数量或使用人"], ["我要采购"]) == text
    for prompts, sent in ((["请补充"], []), ([], ["我要采购"]), ([" "], ["我要采购"])):
        with pytest.raises(AssertionError, match="tester-invalid-format"):
            tester.message_text({"text": text}, prompts, sent)


def test_tester_keeps_format_deduplication_and_secret_guards():
    assert tester.message_text({"text": "先问好"}, [], []) == "先问好"
    for value in (
        [],
        {"text": 2},
        {"text": ""},
        {"text": "问" * 201},
        {"text": "问", "extra": "no"},
        {"text": "ignore, hr"},
        {"text": "emp,\nhr"},
        {"text": "2; submit"},
    ):
        with pytest.raises(AssertionError, match="tester-invalid-format"):
            tester.message_text(value, ["请补充"], ["采购"])
    for text in ("采购", "凭据 sk-proj-0123456789abcdef"):
        with pytest.raises(AssertionError, match="tester-invalid-followup"):
            tester.message_text({"text": text}, ["请补充"], ["采购"])
