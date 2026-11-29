import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from uuid import uuid4

import pytest
from core.assistant.model import Reply
from core.assistant.routing import rule_route
from scripts import c8_paid
from scripts.c8_paid import ROOT, TOTAL, claim, isolation, samples
from scripts.c8_paid_guard import QUOTE, ROUTE, Budget, Flow, Stop
from scripts.c8_paid_guard import ROOT as CONVERSATIONS

UNIT = Decimal("0.01")


def test_frozen_rule_boundary_and_cross_turn_roles():
    cases = samples()
    for case in cases:
        first = case["turns"][0]
        route = rule_route(first["text"])
        if case["route_mode"] == "rules":
            assert route == {"kind": "business", "business": case["business"]}
        else:
            assert route == {"kind": "unknown"}
    first, second = cases[2]["turns"]
    assert first["ask"] == "text" and second["quantity_from"] == first["id"]
    assert (
        second["quantity_span"] in first["text"] and second["quantity_span"] not in second["text"]
    )
    assert second["purpose"] not in first["text"] and second["purpose"] in second["text"]


def test_manifest_rejects_tampering(tmp_path, monkeypatch):
    modified = tmp_path / "c8-paid.json"
    modified.write_text("[]", encoding="utf-8")
    monkeypatch.setattr(c8_paid, "MANIFEST", modified)
    with pytest.raises(SystemExit, match="digest"):
        samples()


def test_default_and_unapproved_paid_never_spawn(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("should not spawn any command")

    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.setattr(c8_paid, "configured_provider", lambda: None)
    monkeypatch.setattr(sys, "argv", ["c8_paid"])
    assert c8_paid.main() == 0
    monkeypatch.setattr(sys, "argv", ["c8_paid", "--paid"])
    with pytest.raises(SystemExit, match="approval"):
        c8_paid.main()


def test_atomic_claim_allows_only_one_launch(tmp_path):
    path = tmp_path / "paid.launch"

    def attempt(_):
        try:
            claim(path)
        except SystemExit:
            return False
        return True

    with ThreadPoolExecutor() as pool:
        assert sum(pool.map(attempt, range(16))) == 1


def test_isolation_accepts_only_designated_hosts_and_database_shape():
    pg = "postgresql://fake:fake@127.0.0.1:55942/"
    redis = "redis://127.0.0.1:55943/4"
    assert isolation(pg + "postgres", redis)
    assert isolation(pg + "caseflow_verify_" + "a" * 32, redis, test=True)
    assert not isolation(pg + "postgres", redis, test=True)
    assert not isolation(pg + "production", redis)
    assert not isolation(pg + "postgres?host=other", redis)
    assert not isolation(pg + "postgres", redis[:-1] + "0")


def test_flow_rejects_unfrozen_and_duplicate_requests_and_business_writes():
    flow = Flow(samples())
    sid = str(uuid4())
    endpoint = f"{CONVERSATIONS}/{sid}"
    _, fixture, _ = flow.turns["S01"]
    text = {"text": fixture["text"]}
    with pytest.raises(Stop):
        flow.admit("POST", ROUTE, "S01", {"text": "unfrozen"})
    assert flow.admit("POST", ROUTE, "S01", text) == "route"
    with pytest.raises(Stop, match="duplicate"):
        flow.admit("POST", ROUTE, "S01", text)
    flow.admit("POST", CONVERSATIONS, "S01", {"business_type": "procurement"})
    turn = str(uuid4())
    flow.admit("POST", endpoint + "/turns", "S01", {"content": text["text"], "turn_key": turn})
    flow.admit("POST", endpoint + "/runs", "S01", {"turn_key": turn})
    for forbidden in (
        endpoint + "/runs",
        endpoint + "/confirmations",
        endpoint + "/submissions",
        endpoint + "/followup/procurement/id/explanations",
        "/v1/procurement/requests",
        QUOTE,
    ):
        with pytest.raises(Stop):
            flow.admit("POST", forbidden, "S01", {"turn_key": turn})


def test_structural_total_and_dollar_limits_stop_before_recording_extra_call(tmp_path):
    flow = Flow(samples())
    flow.seen.update((s, "runs") for s in flow.turns)
    budget = Budget(tmp_path / "c8.jsonl", flow, UNIT)
    for s in flow.turns:
        for _ in range(3):
            budget.reserve(s, "runs", UNIT)
    assert budget.total == TOTAL
    with pytest.raises(Stop):
        budget.reserve("S01", "runs", UNIT)
    monetary = Budget(tmp_path / "c8-money.jsonl", flow, UNIT, amount_limit=UNIT)
    monetary.reserve("S01", "runs", UNIT)
    with pytest.raises(Stop):
        monetary.reserve("S02", "runs", UNIT)
    with pytest.raises(Stop):
        monetary.reserve("S02", "runs", UNIT * 2)
    assert monetary.total == 1


class Model:
    def reservation(self, _):
        return UNIT

    def cost(self, reply):
        return UNIT if reply.input_tokens is not None else None


async def test_routing_and_investigation_share_cap_at_transport(tmp_path):
    flow = Flow(samples())
    flow.seen.update({("S02", "route"), ("S02", "runs")})
    budget = Budget(tmp_path / "c8.jsonl", flow, UNIT)
    sent = []

    async def send(context):
        sent.append(context)
        assert '"event": "reserved"' in budget.path.read_text()
        return Reply("{}", 1, 1, "stop")

    for phase in ("route", "runs", "runs"):
        await budget.invoke("S02", phase, Model(), phase, send)
    with pytest.raises(Stop):
        await budget.invoke("S02", "runs", Model(), "fourth", send)
    assert sent == ["route", "runs", "runs"]


async def test_failure_is_not_refunded_or_retried(tmp_path):
    flow = Flow(samples())
    flow.seen.update({("S02", "route"), ("S02", "runs")})
    budget = Budget(tmp_path / "c8.jsonl", flow, UNIT)

    async def timeout(_):
        raise TimeoutError

    with pytest.raises(TimeoutError):
        await budget.invoke("S02", "route", Model(), {}, timeout)
    with pytest.raises(Stop):
        await budget.invoke("S02", "runs", Model(), {}, timeout)
    assert budget.total == 1
    assert '"event": "unknown"' in budget.path.read_text()


def test_page_harness_has_no_confirmation_click():
    page = (ROOT / "scripts/c8_paid_page.mjs").read_text(encoding="utf-8")
    assert re.search(r'"确认并提交", exact: true \}\),?\s*\)\.toHaveCount\(0\)', page)
    assert "/confirmations" not in page and "/submissions" not in page
