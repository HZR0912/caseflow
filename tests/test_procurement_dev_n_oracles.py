"""Unpaid fixed-proposal controls for the independent development acceptance bank."""

import json
import subprocess
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
import respx
from apps.api.settings import PlanningProvider
from scripts.procurement_conversation_acceptance import ROOT, _summarize_wire, observed_canary
from scripts.procurement_conversation_acceptance_tester import dynamic_case
from scripts.procurement_conversation_dev_bank import (
    DEV_N_IDS,
    bank_digest,
    browser_projection,
    get_scenario,
)

from tests import procurement_conversation_acceptance as runner
from tests import procurement_dev_n_oracles as oracle
from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p7_procurement_integration import procurement
from tests.test_procurement_interpreter_integration import (
    ScriptedInterpreterModel,
    install_interpreter,
    proposal,
)

__all__ = ["closed", "opa_server", "procurement"]

TEXT = {
    "N01": (
        "请为 emp 采购一席 observability-seat，为 hr 采购一席 code-seat。",
        "把已有 observability-seat 改为两席，给 emp 和 peer 各一席，保留 code-seat 行；"
        "code-seat 目录单价是多少？",
        "用途是链路监控联调。",
    ),
    "N02": (
        "请给 emp 采购一席 code-seat，给 hr 采购一席 observability-seat。",
        "将 code-seat 的使用人从 emp 改为 peer，删除 observability-seat 行。",
        "用途是代码库迁移验证。",
    ),
    "N03": ("请给我自己采购一席 observability-seat，预算上限 300 元。", "用途是接口延迟观测。"),
    "N04": ("我打算给自己采购一席 code-seat，就我本人使用。", "用途是单元测试环境搭建。"),
    "N05": (
        "请给 emp 采购一席 observability-seat。",
        "改已有 observability-seat 的使用人为 peer，又删除这行。"
        "observability-seat 有没有可复用席位？",
        "先不买了，暂缓这次采购办理。",
    ),
    "N06": (
        "给 emp 办理一席 observability-seat，用于线上告警排障。"
        "只能复用现有席位，不够就停止，不能补购。observability-seat 的目录单价是多少？",
    ),
    "N07": ("请给 back_emp 采购一席 code-seat，用于跨部门接口联调。",),
    "N08": ("在哪里办理新员工入职资源？",),
    "N09": ("给自己采购一席 ci-seat，用于学习脚本调试；软件采购审批门槛是多少？",),
    "N10": (
        "给 emp 办理一席 code-seat，只能复用现有席位，不够就停止，不能补购。",
        "用途是历史模块复用维护。",
    ),
}


def add(item, person, **kwargs):
    return dict(op="add_line", item_id=item, recipients=[person], quantity=1, **kwargs)


def update(item, *people, **kwargs):
    return dict(
        op="update_line",
        target_item_id=item,
        recipients=list(people),
        recipients_mode="replace",
        **kwargs,
    )


def inquiry(topic, item=None):
    return dict(
        op="ask_inquiry",
        topic=topic,
        item_id=item,
        question={
            "directory_price": f"{item} 的目录单价多少？",
            "reusable_license": f"{item} 有没有可复用席位？",
            "policy": "软件采购审批门槛是多少？",
        }[topic],
    )


def purpose(case_id):
    return dict(op="set_draft_meta", purpose=oracle.N_PURPOSE[case_id])


OBS, CODE = oracle.OBS, oracle.CODE
REMOVE_OBS = dict(op="remove_line", target_item_id=OBS)
HARD = dict(reuse_mode="required", shortfall_policy="block")
OPS = {
    "N01": [
        proposal(add(OBS, "emp"), add(CODE, "hr")),
        proposal(update(OBS, "emp", "peer", quantity=2), inquiry("directory_price", CODE)),
        proposal(purpose("N01")),
    ],
    "N02": [
        proposal(add(CODE, "emp"), add(OBS, "hr")),
        proposal(update(CODE, "peer"), REMOVE_OBS),
        proposal(purpose("N02")),
    ],
    "N03": [
        proposal(add(OBS, "我自己"), dict(op="set_draft_meta", budget_cents=30_000)),
        proposal(purpose("N03")),
    ],
    "N04": [proposal(add(CODE, "我本人")), proposal(purpose("N04"))],
    "N05": [
        proposal(add(OBS, "emp")),
        proposal(update(OBS, "peer"), REMOVE_OBS, inquiry("reusable_license", OBS)),
    ],
    "N06": [proposal(add(OBS, "emp", **HARD), purpose("N06"), inquiry("directory_price", OBS))],
    "N07": [proposal(add(CODE, "back_emp"), dict(op="set_draft_meta", purpose="跨部门接口联调"))],
    "N08": [proposal(dict(op="route_other_business", business="onboarding"))],
    "N09": [
        proposal(
            add("ci-seat", "intern"),
            dict(op="set_draft_meta", purpose="学习脚本调试"),
            inquiry("policy"),
        )
    ],
    "N10": [proposal(add(CODE, "emp", **HARD)), proposal(purpose("N10"))],
}


def project(body, request, prior, case_id):
    # Exercise the actual browser wire projection, not a Python reconstruction.
    source = """
import {readFileSync} from 'node:fs';
import {projectDevIntake} from './scripts/procurement_conversation_acceptance_browser.mjs';
const [body, req, prior, projection] = JSON.parse(readFileSync(0, 'utf8'));
console.log(JSON.stringify(projectDevIntake(body, req, prior, projection)));
"""
    result = subprocess.run(
        ["node", "--input-type=module", "-e", source],
        cwd=ROOT,
        input=json.dumps([body, request, prior, browser_projection(case_id)]),
        text=True,
        capture_output=True,
        timeout=15,
        check=True,
    )
    parsed = json.loads(result.stdout)
    return parsed, parsed.pop("lines")


def call(method, path, status=200, result=None):
    return {"method": method, "path": path, "status": status, "result": result}


def admin(headers):
    return {**headers, "Idempotency-Key": str(uuid4())}


async def handoff(c, req, history, headers):
    api = c["client"]
    created = await api.post(
        oracle.CONV,
        headers=admin(headers),
        json={
            "business_type": "procurement",
            "procurement_intake": req,
        },
    )
    assert created.status_code == 200
    sid, version = (created.json()[k] for k in ("id", "version"))
    path = f"{oracle.CONV}/{sid}/turns"
    calls = [call("POST", oracle.CONV, created.status_code)]
    for content, key in history:
        res = await api.post(
            path,
            headers=admin(headers),
            json={
                "turn_key": str(uuid4()),
                "expected_version": version,
                "content": content,
                "intake_key": key,
            },
        )
        assert res.status_code == 200
        version = res.json()["version"]
        calls.append(call("POST", path, res.status_code))
    return sid, calls


async def readback(c, actor, sid):
    path = f"{oracle.CONV}/{sid}"
    view = await c["client"].get(path, headers=auth(actor))
    workspace = await c["client"].get(path + "/procurement-workspace", headers=auth(actor))
    assert view.status_code == workspace.status_code == 200
    view, workspace = view.json(), workspace.json()
    slots = dict(
        requirement=runner.form(view["requirement_state"], include_budget=True),
        workspace=runner.form(workspace["draft"], include_budget=True),
    )
    return view, workspace, slots


@pytest.mark.integration
@pytest.mark.parametrize("case_id", DEV_N_IDS)
async def test_n_backend_fixed_proposal_with_real_isolated_api(procurement, case_id):
    c = procurement
    scenario = get_scenario(case_id)
    actor, api = scenario.actor, c["client"]
    headers = auth(actor)
    preflight = await oracle.n_preflight(c, case_id)
    baseline = await runner.snapshot(c)
    if case_id == "N10":
        assert preflight == {"available": 2, "seeded_seats": 2}
        assert [(x["item"], x["quantity"]) for x in baseline["orders"]] == [(CODE, 2)]
        assert await oracle.available_stock(c, actor, CODE, "front") == 2
    model = ScriptedInterpreterModel(OPS[case_id])
    install_interpreter(c, model)
    key, sid, code_line_id = None, None, None
    history, turns = [], []
    for number, text in enumerate(TEXT[case_id], 1):
        req = dict(content=text, unified=True, intake_key=key)
        result = await api.post(oracle.INTAKE, json=req, headers=headers)
        assert result.status_code == 200
        body = result.json()
        projected, lines = project(body, req, key, case_id)
        if case_id == "N02":
            (code,) = [x for x in body["requirement"]["lines"] if x["item_id"] == CODE]
            if number == 1:
                code_line_id = code["line_id"]
            else:
                assert code["line_id"] == code_line_id
        is_handoff = number == scenario.handoff_round
        key = body.get("intake_key") or key
        history.append((text, key))
        turn = {
            "op": "send",
            "ui": None,
            "before": baseline,
            "network": [call("POST", oracle.INTAKE, result.status_code)],
        }
        persisted = None
        if is_handoff:
            sid, writes = await handoff(c, req | {"intake_key": key}, history, headers)
            turn["network"].extend(writes)
            view, workspace, slots = await readback(c, actor, sid)
            turn.update(slots)
            persisted = oracle.persisted(case_id, turn, view, workspace)
            assert persisted, (case_id, slots, view["requirement_state"].get("lines"))
            if case_id in {"N03", "N04"}:
                outsider = await api.get(f"{oracle.CONV}/{sid}", headers=auth("lead"))
                assert outsider.status_code in {403, 404}
        turn["after"] = await runner.snapshot(c)
        turns.append(turn)
        delta, effects = oracle.send_effects(turns, number=number, handoff=is_handoff, sid=sid)
        row = dict(
            response=projected,
            lines=lines or [],
            dom=None,
            persisted=persisted,
            conversation_delta=delta,
            no_writes=effects,
            http=result.status_code,
        )
        # A fixed API control must never accidentally certify the browser side.
        assert oracle.n_round_oracle(case_id, number, row, turn, preflight) == (True, False), (
            case_id,
            number,
            projected,
            lines,
            delta,
            effects,
        )
    if case_id == "N03":
        await check_real_preview(c, sid, actor)
    elif sid:
        before = await runner.snapshot(c)
        view, workspace, slots = await readback(c, actor, sid)
        read_turn = dict(before=before, after=await runner.snapshot(c), ui=None, network=[])
        assert oracle.reload_oracle(
            case_id,
            read_turn,
            sid=sid,
            persisted_ok=oracle.persisted(case_id, slots, view, workspace),
        ) == (True, False)
    if case_id == "N10":
        assert await oracle.available_stock(c, actor, CODE, "front") == 2
        after = await runner.snapshot(c)
        for field in ("orders", "balance_cents", "purchases", "delivered_people", "receipts"):
            assert after[field] == baseline[field]
    assert len(model.contexts) == len(OPS[case_id])


async def check_real_preview(c, sid, actor):
    """Reproduce the two browser writes, then measure the prepare-only footprint."""
    headers, api = auth(actor), c["client"]
    path = f"{oracle.CONV}/{sid}"
    view, workspace, _ = await readback(c, actor, sid)
    draft = workspace["draft"]
    before = await runner.snapshot(c)
    saved = await api.post(
        path + "/turns",
        headers=admin(headers),
        json={
            "turn_key": str(uuid4()),
            "expected_version": view["version"],
            "content": "保存采购草稿",
            "facts": {
                "procurement_draft": json.dumps(
                    {"lines": draft["lines"], "purpose": draft["purpose"]}
                )
            },
        },
    )
    assert saved.status_code == 200
    prepared = await api.post(
        path + "/procurement-prepare",
        headers=headers,
        json={"expected_version": saved.json()["version"]},
    )
    assert prepared.status_code == 200
    view, workspace, slots = await readback(c, actor, sid)
    after = await runner.snapshot(c)
    retained = oracle.persisted("N03", slots, view, workspace)
    assert retained
    assert (
        after["quotes"] == before["quotes"]
    )  # supplier quote endpoint signs without a persisted operation
    turn = dict(
        before=before,
        after=after,
        ui=None,
        network=[
            call("POST", path + "/turns", saved.status_code),
            call("POST", path + "/procurement-prepare", prepared.status_code, prepared.json()),
        ],
    )
    assert oracle.preview_oracle(turn, sid=sid, persisted_ok=retained) == (
        True,
        False,
        True,
        dict(zip(oracle.AMOUNT_KEYS, oracle.BUDGET_AMOUNTS, strict=True)),
    )


def test_multiline_reload_cannot_pass_with_one_matching_line_or_mixed_people():
    good = {
        "purpose_sha256": oracle.digest(oracle.N_PURPOSE["N01"]),
        "budget_cents": None,
        "lines": deepcopy(list(oracle.N_LINES["N01"][-1])),
    }
    assert oracle.form_matches("N01", good)
    assert not oracle.form_matches("N01", good | {"lines": good["lines"][:1]})
    good["lines"][1]["people"] = ["peer"]
    assert not oracle.form_matches("N01", good)


def test_n_dual_scores_accumulate_instead_of_being_overwritten():
    r = runner.Runner(None, dynamic_case("N01"))
    r.add_extended_scores(False, True)
    r.add_extended_scores(True, False)
    r.add_extended_scores(True, True)
    assert (r.assessment["backend_state_ok"], r.assessment["ui_parity_ok"]) == (False, False)


def test_n08_backend_route_and_current_dom_button_are_independent():
    response = dict(
        action="route_business",
        status="not_handled",
        route="business",
        business="onboarding",
        second_null=True,
        can_start=True,
        empty=True,
        has_key=False,
    )
    dom = dict(start_business="onboarding", has_start=True, denied=False)
    row = dict(response=response, dom=dom, lines=[], http=200, conversation_delta=0, no_writes=True)
    turn = {
        "ui": dict(entry=True, sid=None, lines=[], request=None, proposal=False, can_submit=False)
    }
    facts = {"can_start": True}
    assert oracle.n_round_oracle("N08", 1, row, turn, facts) == (True, True)
    dom["start_business"] = "offboarding"
    assert oracle.n_round_oracle("N08", 1, row, turn, facts) == (True, False)
    dom["start_business"], response["second_null"] = "onboarding", False
    assert oracle.n_round_oracle("N08", 1, row, turn, facts) == (False, True)


def test_n_bank_hash_required_in_frozen_cases(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "RUN", str(tmp_path))
    monkeypatch.setattr(runner, "TIER", "development")
    monkeypatch.setattr(runner, "MODE", "model-enabled")
    monkeypatch.setattr(runner, "RUN_IDS", ["N01"])
    monkeypatch.setattr(runner, "load_suite", lambda *args: ({}, {}))
    manifest = dict(tier="development", mode="model-enabled", case_ids=["N01"], suite_sha256={})
    path = tmp_path / "build.json"
    path.write_text(json.dumps(manifest))
    with pytest.raises(AssertionError, match="development-bank-freeze-mismatch"):
        runner.frozen_cases.__wrapped__()
    path.write_text(json.dumps(manifest | {"bank_sha256": bank_digest()}))
    assert runner.frozen_cases.__wrapped__() == {"N01": dynamic_case("N01")}


def test_n03_preview_separates_amounts_dom_and_unexpected_writes():
    sid = str(uuid4())
    path = f"{oracle.CONV}/{sid}"
    before = dict(
        tables=["memory_sessions:1:old", "assistant_turns:2:old", "assistant_events:2:old"],
        orders=[],
    )
    after = dict(
        tables=["memory_sessions:1:new", "assistant_turns:3:new", "assistant_events:3:new"],
        orders=[],
    )
    amounts = dict(zip(oracle.AMOUNT_KEYS, oracle.BUDGET_AMOUNTS, strict=True))
    result = {"status": "over_budget", **amounts}
    ui = dict(
        sid=sid,
        entry=False,
        purpose_sha256=oracle.digest(oracle.N_PURPOSE["N03"]),
        budget_cents=30_000,
        lines=[oracle.line(OBS, "emp")],
        can_submit=False,
        signals=["budget"],
        proposal=False,
        request=None,
    )
    posts = [
        call("POST", path + "/turns"),
        call("POST", path + "/procurement-prepare", result=result),
    ]
    turn = dict(ui=ui, before=before, after=after, network=posts)

    def score(**changes):
        return oracle.preview_oracle(turn | changes, sid=sid, persisted_ok=True)[:3]

    assert score() == (True, True, True)
    assert score(ui=ui | {"can_submit": True}) == (True, False, True)
    assert score(ui=ui | {"signals": []}) == (True, False, True)
    for forbidden in ("/confirmation", "/submit", "/proposals"):
        assert score(network=[*posts, call("POST", path + forbidden)]) == (False, True, False)
    assert score(after=after | {"orders": ["unexpected"]}) == (False, True, False)
    result["total_cents"] = 75_000.0
    assert score() == (False, True, True)
    result.update(total_cents=75_000, budget_cents=35_000, excess_cents=40_000)
    assert score() == (False, True, True)


async def test_n09_runner_projects_switch_and_recovered_wire_without_raw_text(
    tmp_path, monkeypatch
):
    for key, value in dict(RUN=str(tmp_path), DEVELOPMENT=True, MODE="model-enabled").items():
        monkeypatch.setattr(runner, key, value)
    for key in ("CASEFLOW_LIVE_BUDGET", "CASEFLOW_FORMAL_BUDGET"):
        monkeypatch.delenv(key, raising=False)
    # Use direct API-contract projection for the mocked browser command exchange.
    body = dict(
        status="forbidden",
        intent="start",
        requirement={},
        ask={"type": "permission"},
        inquiry={"topic": "policy", "status": "found", "items": [{}]},
    )
    text = TEXT["N09"][0]
    projected, lines = project(body, {"content": text}, None, "N09")
    response = projected | {"lines": lines, "http_status": 200}
    dom = dict.fromkeys(runner.EXT_DOM, False) | {
        "price_count": 0,
        "price_cents": None,
        "price_sku": None,
        "reusable": None,
        "scope_denied": True,
        "procurement_denied": True,
        "start_business": None,
        "policy": True,
    }
    endpoint = "https://tester.invalid/v1"
    marker = "raw-provider-secret-marker"
    provider = PlanningProvider(
        name="offline", base_url=endpoint, model="gpt-6.2-sol", api_key=marker
    )
    raw = dict(
        sid=None,
        request=None,
        bundle="0" * 64,
        proposal=False,
        can_submit=False,
        entry=True,
        errors=0,
        external=0,
        purpose=None,
        fields=[],
        messages=[],
        text=text,
        assistant_text="",
        user_turns=1,
        chat_messages=[],
        guidance=[],
    )
    snapshots = dict.fromkeys(runner.CANARY_EVIDENCE["rounds"][0]["before"])
    snapshots.update(
        tables=["memory_sessions:0:before"],
        orders=[],
        delivered_people=[],
        requests=[],
    )
    monkeypatch.setattr(runner, "snapshot", AsyncMock(return_value=snapshots))
    commands = []

    def exchange(cmd):
        commands.append(cmd)
        if cmd["op"] == "teardown":
            return dict(ok=True, calls=[], state=None)
        if cmd["op"] == "send":
            return dict(
                ok=True,
                calls=[call("POST", oracle.INTAKE)],
                state=raw,
                extended=dict(responses=[response], dom=dom),
            )
        return dict(ok=True, calls=[call("GET", "/v1/workspace/capabilities")], state=raw)

    live = SimpleNamespace(
        out=tmp_path,
        c={},
        browser=True,
        start=AsyncMock(),
        exchange=exchange,
        provider=provider,
        asset_hash=raw["bundle"],
    )

    class ReplyStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            choice = dict(index=0, delta=dict(content=json.dumps(dict(action="reply", text=text))))
            yield f"data: {json.dumps(dict(choices=[choice]))}\n\n".encode()
            yield b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n'
            yield b"data: [DONE]\n\n"

    async def attempt():
        batch = []
        await runner.test_live_case(batch, {"N09": dynamic_case("N09")}, live, "N09")
        return batch

    with respx.mock(assert_all_mocked=True) as router:
        route = router.post(endpoint + "/chat/completions").mock(
            side_effect=[
                httpx.RemoteProtocolError(marker),
                httpx.Response(
                    200, headers={"Content-Type": "text/event-stream"}, stream=ReplyStream()
                ),
            ]
        )
        (case,) = await attempt()
    assert len(case["attempts"]) == 1 and case["status"] == "passed"
    assert case["backend_state_ok"] is case["ui_parity_ok"] is True
    assert [(cmd["op"], cmd.get("actor")) for cmd in commands] == [
        ("open", "lead"),
        ("switch-role", "intern"),
        ("send", None),
        ("teardown", None),
    ]
    assert commands[2]["projection"] == browser_projection("N09")
    assert route.call_count == 2
    assert all(json.loads(call.request.content)["stream"] is True for call in route.calls)
    assert not (tmp_path / "N09-replay.json").exists()
    for path in tmp_path.iterdir():
        content = path.read_text(encoding="utf-8")
        assert marker not in content and text not in content and endpoint not in content
    report = json.loads((tmp_path / "N09.json").read_bytes())
    assert observed_canary("N09", report["rounds"])
    sidecar = json.loads((tmp_path / "N09-dev-1.json").read_bytes())
    assert sidecar["provider_diag"] is None
    assert [row["client_intent"] for row in sidecar["wire"]] == ["cold", "cold"]
    assert _summarize_wire(sidecar["wire"], 1) == (
        {"physical_calls": 2, "transport_errors": 1, "recovered_rounds": 1, "http_errors": 0},
        {1},
        1,
    )


async def test_n10_preflight_failure_writes_no_wire_and_never_starts(tmp_path, monkeypatch):
    for key, value in dict(RUN=str(tmp_path), DEVELOPMENT=True, MODE="model-enabled").items():
        monkeypatch.setattr(runner, key, value)
    preflight = AsyncMock(side_effect=AssertionError("private contents"))
    monkeypatch.setattr(oracle, "n_preflight", preflight)
    live = SimpleNamespace(out=tmp_path, c={}, browser=None, start=AsyncMock())
    batch = []
    with pytest.raises(pytest.fail.Exception, match="infra_error: n-preflight-failed"):
        await runner.test_live_case(batch, {"N10": dynamic_case("N10")}, live, "N10")
    preflight.assert_awaited_once_with({}, "N10")
    live.start.assert_not_awaited()
    sidecar = json.loads((tmp_path / "N10-dev-1.json").read_bytes())
    assert not sidecar["rounds"] and not sidecar["wire"]
    assert sidecar["backend_state_ok"] is sidecar["ui_parity_ok"] is None
    assert "private contents" not in (tmp_path / "N10.json").read_text()
