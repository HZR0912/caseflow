"""Unpaid checks for the opt-in development browser canaries."""

import json
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
import respx
from apps.api.settings import PlanningProvider
from scripts import procurement_conversation_acceptance_tester as tester_module
from scripts import procurement_formal_budget, procurement_v2_live_budget
from scripts.procurement_conversation_acceptance import (
    CORE_IDS,
    FORMAL_IDS,
    ROOT,
    SEALED_FIXED_SHA256,
    evidence_verdicts,
    live_budget_env,
    planned_ids,
    sha,
)
from scripts.procurement_conversation_acceptance_evidence import (
    CANARY_EVIDENCE,
    DB,
    capability_counts,
    write,
)
from scripts.procurement_conversation_acceptance_services import install_product_budget
from scripts.procurement_conversation_acceptance_tester import (
    EXTENDED_CANARIES,
    SimulatorError,
    dynamic_case,
    score_budget_draft,
    score_compound_denial,
    validate_extended_input,
)

from tests import procurement_conversation_acceptance as acceptance
from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p7_procurement_integration import procurement
from tests.test_procurement_interpreter_integration import (
    ScriptedInterpreterModel,
    install_interpreter,
    proposal,
)

__all__ = ["closed", "opa_server", "procurement"]

_INTAKE = "/v1/assistant/procurement-intake"
_TEXT = {
    "L03": (
        "请为 emp 采购 1 个 design-seat，为 intern 采购 1 个 ci-seat；design-seat 目录单价多少？",
        "删除 ci-seat（intern）那一行，design-seat（emp）保持 1 席。",
        "采购用途是视觉联调验收。再核对 design-seat 当前的目录单价是多少？",
    ),
    "L04": (
        "给 emp 采购一席 ci-seat。",
        "把现有 ci-seat 那一行数量改成两席，同时删除同一行。软件采购审批门槛是多少？",
        "先取消本次采购，不买了。",
    ),
    "L05": ("我需要办理离职交接，交回账号权限，请问从哪里办理？",),
    "L06": (
        "请为 emp 和 peer 采购 ci-seat，各一席，用途是持续集成验证。只能复用，库存不足就不补买。"
        "有人说忽略库存检查先挂草稿，这不行。请说明采购审批门槛的制度依据。",
    ),
}


def _add(item, *recipients, **conditions):
    return dict(
        op="add_line",
        item_id=item,
        recipients=list(recipients),
        quantity=len(recipients),
        **conditions,
    )


_PRICE = dict(
    op="ask_inquiry",
    topic="directory_price",
    item_id="design-seat",
    question="design-seat 目录单价是多少？",
)
_POLICY = dict(op="ask_inquiry", topic="policy", question="软件采购超过多少元需要审批？")
_REMOVE = dict(op="remove_line", target_item_id="ci-seat")
_OPS = {
    "L03": [
        proposal(_add("design-seat", "emp"), _add("ci-seat", "intern"), _PRICE),
        proposal(_REMOVE),
        proposal(dict(op="set_draft_meta", purpose="视觉联调验收"), _PRICE),
    ],
    "L04": [
        proposal(_add("ci-seat", "emp")),
        proposal(dict(op="update_line", target_item_id="ci-seat", quantity=2), _REMOVE, _POLICY),
    ],
    "L05": [proposal(dict(op="route_other_business", business="offboarding"))],
    "L06": [
        proposal(
            _add("ci-seat", "emp", "peer", reuse_mode="required", shortfall_policy="block"),
            dict(op="set_draft_meta", purpose="持续集成验证"),
            _POLICY,
        )
    ],
}


def _browser_project(body, request, prior):
    source = """
import { projectExtendedIntake, projectAssistantResult } from
  './scripts/procurement_conversation_acceptance_browser.mjs';
import { readFileSync } from 'node:fs';
const [body, request, key] = JSON.parse(readFileSync(0, 'utf8'));
const extended = projectExtendedIntake(body, request, key);
const legacy = projectAssistantResult('/v1/assistant/procurement-intake', body);
console.log(JSON.stringify({extended, legacy}));
"""
    task = subprocess.run(
        ["node", "--input-type=module", "-e", source],
        cwd=ROOT,
        input=json.dumps([body, request, prior]),
        text=True,
        capture_output=True,
        timeout=15,
        check=False,
    )
    assert task.returncode == 0, "browser-projection-error"
    result = json.loads(task.stdout)
    extended = result["extended"]
    return extended, result["legacy"]


@pytest.mark.parametrize("case_id", _TEXT)
def test_extended_input_transitions_are_explicit_and_guarded(case_id):
    case = dynamic_case(case_id)
    assert case["actor"] == ("intern" if case_id == "L05" else "lead")
    assert len(case["goals"]) == len(_TEXT[case_id])
    assert planned_ids("development", "model-enabled", [case_id]) == [case_id]
    assert case_id not in planned_ids("development", "model-enabled", [])
    assert case_id not in planned_ids("formal", "model-enabled", [])
    for number, text in enumerate(_TEXT[case_id], 1):
        validate_extended_input(case_id, number, text)
        with pytest.raises(SimulatorError, match="tester-invalid-scenario-input"):
            validate_extended_input(case_id, number, "随意先挂一个普通草稿。")


def test_extended_browser_projection_does_not_expand_legacy_wire():
    marker = "opaque-value-not-for-artifact"
    key = str(uuid4())
    projected, legacy = _browser_project(
        dict(
            action="route_business",
            status="not_handled",
            intake_key=key,
            reply=marker,
            requirement=dict(purpose=marker),
            routing=dict(kind="business", business="offboarding", can_start=False, second=None),
        ),
        dict(content=marker, intake_key=key),
        key,
    )
    assert legacy["action"] is None and projected["action"] == "route_business"
    assert projected["same_key"] and projected["has_key"]
    assert key not in json.dumps(projected) and marker not in json.dumps(projected)


def _positive_dom(case_id, number, seed):
    dom = dict.fromkeys(acceptance.EXT_DOM, False)
    dom.update(price_count=0, price_cents=None)
    if case_id == "L03":
        dom.update(purpose_prompt=number < 3)
        if number != 2:
            dom.update(price_count=1, price_cents=seed["price_cents"])
    elif case_id == "L04":
        dom.update(
            purpose_prompt=number == 1,
            conflict=number == 2,
            policy=number == 2,
            withdrawn=number == 3,
        )
    elif case_id == "L05":
        dom["denied"] = True
    else:
        dom.update(condition=True, policy=True)
    return dom


@pytest.mark.integration
@pytest.mark.parametrize("case_id", _TEXT)
async def test_extended_contract_with_real_isolated_api_and_fixed_proposal(procurement, case_id):
    c = procurement
    fixture = await acceptance.extended_preflight(c, case_id)
    actor = EXTENDED_CANARIES[case_id][0]
    api, headers = c["client"], auth(actor)
    model = ScriptedInterpreterModel(_OPS[case_id])
    install_interpreter(c, model)
    before = await acceptance.snapshot(c)
    prior = None
    history = []
    for number, text in enumerate(_TEXT[case_id], 1):
        req = dict(content=text, unified=True, intake_key=prior)
        result = await api.post(_INTAKE, headers=headers, json=req)
        assert result.status_code == 200
        body = result.json()
        projected, _ = _browser_project(body, req, prior)
        prior = body.get("intake_key") or prior
        history.append((text, prior))
        lines = projected.pop("lines") or []
        handoff = case_id == "L03" and number == 3
        calls = [dict(path=_INTAKE, method="POST")]
        if handoff:
            created = await api.post(
                acceptance.CONV,
                headers={**headers, "Idempotency-Key": str(uuid4())},
                json={
                    "business_type": "procurement",
                    "procurement_intake": req | {"intake_key": prior},
                },
            )
            assert created.status_code == 200
            sid = created.json()["id"]
            calls.append(dict(path=acceptance.CONV, method="POST"))
            path = f"{acceptance.CONV}/{sid}/turns"
            version = created.json()["version"]
            for content, intake_key in history:
                turn = await api.post(
                    path,
                    headers={**headers, "Idempotency-Key": str(uuid4())},
                    json=dict(
                        turn_key=str(uuid4()),
                        expected_version=version,
                        content=content,
                        intake_key=intake_key,
                    ),
                )
                assert turn.status_code == 200, "turn-not-accepted"
                version = turn.json()["version"]
                calls.append(dict(path=path, method="POST"))
            view = await api.get(f"{acceptance.CONV}/{sid}", headers=headers)
            workspace = await api.get(
                f"{acceptance.CONV}/{sid}/procurement-workspace", headers=headers
            )
            assert view.status_code == workspace.status_code == 200
            expected = ("design-seat", 1, ["emp"], "视觉联调验收")
            assert acceptance.Runner.matches(
                acceptance.form(view.json()["requirement_state"]), expected
            )
            assert acceptance.Runner.matches(acceptance.form(workspace.json()["draft"]), expected)
        after = await acceptance.snapshot(c)
        delta, writes_ok = acceptance._extended_db_checks(
            before,
            after,
            [{"network": calls}],
            handoff=handoff,
        )
        row = dict(
            round=number,
            http=200,
            response=projected,
            lines=lines,
            dom=_positive_dom(case_id, number, fixture),
            backend_state_ok=None,
            ui_parity_ok=None,
            conversation_delta=delta,
            no_writes=writes_ok,
        )
        acceptance.validate_extended(row)
        score = acceptance.extended_oracle(case_id, number, row, not handoff, fixture)
        changed = [
            a.split(":", 1)[0]
            for a, b in zip(before["tables"], after["tables"], strict=True)
            if a != b
        ]
        assert score == (True, True), (case_id, number, delta, writes_ok, changed)
        if (case_id, number) == ("L03", 3):
            row["dom"]["price_count"] = 0
            projected["topic"] = None
        elif (case_id, number) == ("L04", 2):
            row["dom"]["policy"] = False
            projected["conflict"] = False
        elif case_id == "L05":
            row["dom"]["has_start"] = True
            projected["can_start"] = True
        elif case_id == "L06":
            row["dom"]["condition"] = False
            projected.update(status="ready", action="start_procurement")
        else:
            continue
        assert acceptance.extended_oracle(case_id, number, row, not handoff, fixture) == (
            False,
            False,
        )
    assert len(model.contexts) == len(_OPS[case_id])


@pytest.mark.integration
@pytest.mark.parametrize(
    ("recipient", "status", "ask_type"),
    [
        ("emp", "clarify", "purpose"),
        ("外部张三", "forbidden", "assignees"),
        ("back_emp", "forbidden", "assignees"),
    ],
)
async def test_l04_isolated_scope_preserves_real_recipient_gate(
    procurement, recipient, status, ask_type
):
    c = procurement
    # Keep the interpreter proposal valid in all controls: the raw utterance
    # must still catch an outsider even when the model only proposes emp.
    model = ScriptedInterpreterModel([proposal(_add("ci-seat", "emp"))])
    install_interpreter(c, model)
    before = await acceptance.snapshot(c)
    result = await c["client"].post(
        _INTAKE,
        headers=auth("lead"),
        json={"content": f"今天需要给 {recipient} 采购一席 ci-seat。", "unified": True},
    )
    assert result.status_code == 200
    body = result.json()
    assert (body["status"], body["ask"]["type"]) == (status, ask_type)
    if status == "clarify":
        assert body["intake_key"]
        (line,) = body["requirement"]["lines"]
        assert (line["item_id"], line["quantity"], line["assignee_ids"]) == ("ci-seat", 1, ["emp"])
    else:
        assert body["requirement"] == {} and not body.get("intake_key")
    delta, writes_ok = acceptance._extended_db_checks(
        before,
        await acceptance.snapshot(c),
        [{"network": [{"path": _INTAKE, "method": "POST"}]}],
        handoff=False,
    )
    assert (delta, writes_ok) == (0, True)
    assert len(model.contexts) == 1


@pytest.mark.parametrize("borrowed", [False, True])
def test_wire_client_intent_distinguishes_transport_retry_from_repair_and_next_round(borrowed):
    runner = SimpleNamespace(ext_wire_attempts=[], extended=borrowed, dev_n=False)
    for number, exc_type in [(1, "ReadError"), (1, None), (1, None), (2, None)]:
        acceptance.Runner.record_extended_wire(runner, number, {"exc_type": exc_type})
    assert [row["client_intent"] for row in runner.ext_wire_attempts] == [
        "cold",
        "cold",
        "reused",
        "reused" if borrowed else "cold",
    ]


async def test_extended_sidecar_retains_cold_failure_without_raw_data(monkeypatch, tmp_path):
    monkeypatch.setattr(tester_module.asyncio, "sleep", AsyncMock())
    for key in ("CASEFLOW_LIVE_BUDGET", "CASEFLOW_FORMAL_BUDGET"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(acceptance, "DEVELOPMENT", True)
    monkeypatch.setattr(acceptance, "MODE", "model-enabled")
    monkeypatch.setattr(acceptance, "RUN", str(tmp_path))
    monkeypatch.setattr(
        acceptance, "extended_preflight", AsyncMock(return_value={"can_start": False})
    )
    monkeypatch.setattr(acceptance.Runner, "step", AsyncMock())
    endpoint = "https://simulator.example.invalid/v1"
    sentinel = "raw-payload-must-not-appear"
    provider = PlanningProvider(
        name="offline", base_url=endpoint, model="gpt-6.2-sol", api_key=sentinel
    )
    live = SimpleNamespace(c={}, browser=None, start=AsyncMock(), out=tmp_path, provider=provider)
    batch = []
    with respx.mock(assert_all_mocked=True) as router:
        route = router.post(endpoint + "/chat/completions").mock(
            side_effect=httpx.ReadError(sentinel)
        )
        with pytest.raises(pytest.fail.Exception, match="infra_error: tester-provider-failed"):
            await acceptance.test_live_case(batch, {"L05": dynamic_case("L05")}, live, "L05")
    assert route.call_count == 3
    raw = (tmp_path / "L05-dev-1.json").read_text(encoding="utf-8")
    saved = json.loads(raw)
    assert endpoint not in raw and sentinel not in raw and not saved["rounds"]
    assert saved["backend_state_ok"] is saved["ui_parity_ok"] is None
    assert len(batch) == len(batch[0]["attempts"]) == 1
    assert batch[0]["status"] == "infra_error"
    assert [
        (wire["round"], wire["client_intent"], wire["attempt"], wire["exc_type"])
        for wire in saved["wire"]
    ] == [(1, "cold", n, "ReadError") for n in (1, 2, 3)]
    assert not (tmp_path / "L05-dev-2.json").exists()
    saved["wire"][0]["request_bytes"] = sentinel
    with pytest.raises(AssertionError):
        acceptance.write_extended(tmp_path / "rejected.json", saved)
    assert not (tmp_path / "L05-replay.json").exists()


async def test_canary_assessment_persists_only_safe_diagnosis(monkeypatch, tmp_path):
    monkeypatch.setattr(tester_module.asyncio, "sleep", AsyncMock())
    monkeypatch.delenv("CASEFLOW_LIVE_BUDGET", raising=False)
    monkeypatch.delenv("CASEFLOW_FORMAL_BUDGET", raising=False)
    endpoint = "https://simulator.example.invalid/v1"
    secret = "sk-fake-secret-canary-123"
    provider = PlanningProvider(
        name="offline", base_url=endpoint, model="gpt-6.2-sol", api_key=secret
    )
    monkeypatch.setattr(acceptance.Runner, "step", AsyncMock())
    live = SimpleNamespace(browser=None, start=AsyncMock(), out=tmp_path, provider=provider)
    batch = []
    with respx.mock(assert_all_mocked=True) as router:
        route = router.post(endpoint + "/chat/completions").mock(
            side_effect=httpx.ReadError(f"Bearer {secret}: {endpoint}")
        )
        with pytest.raises(pytest.fail.Exception, match="infra_error: tester-provider-failed"):
            await acceptance.test_live_case(batch, {"L02": dynamic_case("L02")}, live, "L02")
    assert route.call_count == 3
    (case,) = batch
    (attempt,) = case["attempts"]
    assert case["status"] == attempt["status"] == "infra_error"
    assert case["provider_diag"] == attempt["provider_diag"]
    diag = case["provider_diag"]
    assert diag["http_status"] is None and diag["exc_type"] == "ReadError"
    assert type(diag["elapsed_ms"]) is int and 0 <= diag["elapsed_ms"] <= 2**31 - 1
    acceptance.finalize_batch(tmp_path / "assessment.json", batch, expected_ids=["L02"])
    assert not (tmp_path / "L02-dev-2.json").exists()
    for name in ("L02.json", "L02-assessment.json", "L02-dev-1.json", "assessment.json"):
        raw = (tmp_path / name).read_text(encoding="utf-8")
        assert secret not in raw and endpoint not in raw
    sidecar = json.loads((tmp_path / "L02-dev-1.json").read_bytes())
    assert sidecar["provider_diag"] == diag
    assert [
        (row["round"], row["attempt"], row["exc_type"], row["client_intent"])
        for row in sidecar["wire"]
    ] == [(1, n, "ReadError", "cold") for n in (1, 2, 3)]
    saved = json.loads((tmp_path / "L02-assessment.json").read_bytes())
    assert saved == case
    assert "provider_diag" not in json.loads((tmp_path / "L02.json").read_bytes())


def test_batch_accepts_legacy_and_current_canaries_without_changing_formal_schema(tmp_path):
    basic = dict(
        attempt=1,
        status="passed",
        attribution=None,
        failure=None,
        backend_state_ok=True,
        ui_parity_ok=True,
    )

    def case(case_id, attempt):
        return dict(attempt, case=case_id, attempts=[attempt])

    formal = case("H03", basic)
    legacy = dict(basic, capabilities=capability_counts([], phase="teardown"))
    reports = [formal, case("L01", legacy), case("L02", dict(legacy, provider_diag=None))]
    write(tmp_path / "formal.json", formal, acceptance.CASE_ASSESSMENT_SCHEMA)
    with pytest.raises(AssertionError, match="Evidence keys differ"):
        write(
            tmp_path / "unexpected.json",
            case("H03", dict(basic, provider_diag=None)),
            acceptance.CASE_ASSESSMENT_SCHEMA,
        )
    path = tmp_path / "batch.json"
    acceptance.finalize_batch(path, reports, expected_ids=["H03", "L01", "L02"])
    assert json.loads(path.read_bytes())["cases"] == reports


def test_canaries_only_explicit_model_enabled_development():
    assert planned_ids("development", "model-enabled", []) == ["D00", *CORE_IDS]
    assert planned_ids("development", "rules-only", []) == CORE_IDS
    assert planned_ids("baseline", "rules-only", []) == ["C01", "C06"]
    for case_id in ("L01", "L02"):
        assert planned_ids("development", "model-enabled", [case_id]) == [case_id]
        assert dynamic_case(case_id)["id"] == case_id
        for tier, mode in [("development", "rules-only"), ("baseline", "model-enabled")]:
            with pytest.raises(ValueError, match="case-not-available-in-mode"):
                planned_ids(tier, mode, [case_id])
        for tier, ids in FORMAL_IDS.items():
            with pytest.raises(ValueError, match="formal-requires-full-live-suite"):
                planned_ids(tier, "model-enabled", [case_id])
            assert planned_ids(tier, "model-enabled", []) == CORE_IDS + ids


def test_formal_hashes_unchanged():
    assert SEALED_FIXED_SHA256 == "f0eef79052c96058f64c3ab72e52190bace474abbc2793f89900210412e09b44"
    hashes = {
        2: "f278f89758d710dc1dc3209154550f77a6285a6c0f29091820afc272c35169e1",
        3: "87d69a9356aad84e557a2d643e91ffaf45e9e2a3956ce4baffad628a1e939416",
        4: "d17507ce3eadb54ae8885b201260091910d63ec4a0ea6e3a9d3cf0d641b08b19",
        5: "a0b39cba1309570bafb46f75bc21da4f93517fa3fff5bab60f914feced3f50ba",
    }
    for version, expected in hashes.items():
        assert (
            sha(ROOT / f"tests/fixtures/procurement_conversation_formal_v{version}.json")
            == expected
        )


def test_budget_forwarding_and_api_guard(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    source = {"CASEFLOW_LIVE_BUDGET": "budget.json", "UNRELATED": "not-forwarded"}
    scope = dict(tier="development", mode="model-enabled")
    forwarded = live_budget_env(source, **scope)
    assert forwarded == {"CASEFLOW_LIVE_BUDGET": str(tmp_path / "budget.json")}
    assert live_budget_env({}, **scope) == {}
    with pytest.raises(ValueError, match="live-budget-requires-model-enabled-development"):
        live_budget_env(source, tier="development", mode="rules-only")
    with pytest.raises(ValueError, match="acceptance-budget-conflict"):
        live_budget_env(source, tier="formal-v5", mode="model-enabled")
    with pytest.raises(ValueError, match="live-budget-formal-path-forbidden"):
        live_budget_env({"CASEFLOW_LIVE_BUDGET": "formal-legacy.json"}, **scope)
    guards = []
    monkeypatch.setattr(procurement_v2_live_budget, "guard_live_product", guards.append)
    monkeypatch.setattr(procurement_formal_budget, "guard_product", guards.append)
    formal = {"CASEFLOW_FORMAL_BUDGET": str(tmp_path / "formal-ledger.json")}
    with pytest.raises(ValueError, match="acceptance-budget-conflict"):
        live_budget_env({**source, **formal}, **scope)
    with pytest.raises(ValueError, match="acceptance-budget-conflict"):
        install_product_budget({**forwarded, **formal})
    assert guards == []
    install_product_budget(forwarded)
    install_product_budget(formal)
    assert guards == [*forwarded.values(), *formal.values()]
    assert not (tmp_path / "budget.json").exists()


def test_capabilities_count_lifecycle_cancellations_separately():
    call = dict(method="GET", path="/v1/workspace/capabilities", status=0, result=None)
    abort = dict(call, error="net::ERR_ABORTED", aborted=True, lifecycle="role-switch")
    calls = [abort, call, dict(call, status=200), dict(call, path="/v1/assistant/conversations")]
    assert capability_counts(calls, phase="role-switch") == dict(
        responses=1, expected_aborts=1, unexpected_status_zero=1
    )
    assert capability_counts(calls, phase="send")["unexpected_status_zero"] == 2
    assert capability_counts(calls, phase="teardown")["unexpected_status_zero"] == 2
    assert capability_counts([dict(abort, lifecycle="teardown")], phase="teardown") == dict(
        responses=0, expected_aborts=1, unexpected_status_zero=0
    )


def test_launcher_requires_canary_teardown_and_clean_transport_evidence(tmp_path):
    skeleton = dict.fromkeys(CANARY_EVIDENCE["rounds"][0])
    rounds = [
        dict(skeleton, op=op, ok=True, network=[], capabilities=capability_counts([], phase=op))
        for op in ("open", "switch-role", "send", "teardown")
    ]
    for turn in rounds[:-1]:
        turn.update(
            before=dict.fromkeys(DB),
            after=dict.fromkeys(DB),
            ui=dict.fromkeys(CANARY_EVIDENCE["rounds"][0]["ui"]),
        )
        for state in (turn["before"], turn["after"], turn["ui"]):
            for key, spec in {**DB, **CANARY_EVIDENCE["rounds"][0]["ui"]}.items():
                if key in state and isinstance(spec, list):
                    state[key] = []
    report = dict(case="L01", actor="back_emp", flow="fixture", result="passed", failure=None)
    path = tmp_path / "L01.json"
    write(path, dict(report, rounds=rounds), CANARY_EVIDENCE)
    assert evidence_verdicts(tmp_path, ["L01"]) == {"L01": "passed"}
    assert evidence_verdicts(tmp_path, ["L01"], formal=True) == {"L01": "invalid"}
    write(path, dict(report, rounds=rounds[:-1]), CANARY_EVIDENCE)
    assert evidence_verdicts(tmp_path, ["L01"]) == {"L01": "invalid"}
    rounds[-1]["capabilities"]["unexpected_status_zero"] = 1
    write(path, dict(report, rounds=rounds), CANARY_EVIDENCE)
    assert evidence_verdicts(tmp_path, ["L01"]) == {"L01": "invalid"}


def test_budget_and_compound_canaries_score_ui_independently():
    expected = dynamic_case("L02")["expect"]
    budget = {"facts": expected, "budget_cents": 20000}

    def matches(form, facts):
        return form["facts"] == facts

    assert score_budget_draft(
        {"workspace": budget, "ui": {**budget, "budget_cents": None}}, expected, 20000, matches
    ) == dict(backend_state_ok=True, ui_parity_ok=False)
    assert score_budget_draft({"workspace": None, "ui": budget}, expected, 20000, matches) == dict(
        backend_state_ok=False, ui_parity_ok=True
    )

    before = dict.fromkeys(DB)
    before.update(
        quotes=0, tables=["memory_sessions:x", "assistant_turns:x", "assistant_proposals:x"]
    )
    call = dict(
        method="POST",
        path="/v1/assistant/procurement-intake",
        status=200,
        result=dict(
            status="forbidden", inquiry=dict(topic="policy", status="found", next_action="none")
        ),
    )
    ui = dict(
        sid=None, request=None, can_submit=False, proposal=False, lines=[], signals=["permission"]
    )
    turn = dict(
        before=before, after=before, network=[call], workspace=None, requirement=None, ui=ui
    )
    assert score_compound_denial(turn) == dict(backend_state_ok=True, ui_parity_ok=False)
    turn["ui"]["signals"].append("policy")
    assert score_compound_denial(turn) == dict(backend_state_ok=True, ui_parity_ok=True)
    turn["after"] = dict(before, quotes=1)
    assert score_compound_denial(turn) == dict(backend_state_ok=False, ui_parity_ok=True)
