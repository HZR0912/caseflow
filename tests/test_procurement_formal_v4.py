import json
import socket
from collections import Counter
from decimal import Decimal
from types import SimpleNamespace

import pytest
from core.assistant.model import ConfiguredModel
from core.errors import ApprovalError
from scripts import procurement_conversation_acceptance as acceptance
from scripts import procurement_conversation_acceptance_tester as tester
from scripts.procurement_conversation_acceptance_services import bind_service_socket
from scripts.procurement_formal_budget import guard_product, journal, reserve

from tests.formal_suite_fixture import suite_paths_with_synthetic_core


def test_v4_planned_ids_require_full_model_enabled_suite():
    ids = acceptance.planned_ids("formal-v4", "model-enabled", [])
    assert ids == acceptance.CORE_IDS + [f"G{n:02}" for n in range(1, 13)]
    with pytest.raises(ValueError, match="formal-requires-full-live-suite"):
        acceptance.planned_ids("formal-v4", "rules-only", [])
    with pytest.raises(ValueError, match="formal-requires-full-live-suite"):
        acceptance.planned_ids("formal-v4", "model-enabled", ["C01"])


def test_v4_fixture_schema_distribution_and_zero_overlap_with_d_e_f(tmp_path):
    paths = suite_paths_with_synthetic_core("formal-v4", tmp_path)
    assert set(paths) == {"core", "retained_v4"}
    fixture = json.loads(paths["retained_v4"].read_text(encoding="utf-8"))
    assert [case["id"] for case in fixture] == [f"G{n:02}" for n in range(1, 13)]
    assert all(acceptance.valid_retained_case(case) for case in fixture)
    assert Counter(case["flow"] for case in fixture) == {
        "dynamic-inquiry": 3,
        "dynamic-draft": 4,
        "dynamic-budget": 3,
        "dynamic-permission": 2,
    }

    cases, hashes = acceptance.load_suite(paths)
    assert list(cases) == acceptance.CORE_IDS + [f"G{n:02}" for n in range(1, 13)]
    assert acceptance.load_suite(paths, hashes)[1] == hashes

    v4_goals = {case["goal"] for case in fixture}
    v4_purposes = {case["expect"][3] for case in fixture if case["expect"] is not None}
    assert len(v4_goals) == 12
    assert len(v4_purposes) == 7

    prior_cases = [tester.dynamic_case("D00")]
    prior_cases.extend(tester.dynamic_case(case_id) for case_id in acceptance.RETAINED_IDS)
    for tier in ("formal-v2", "formal-v3"):
        prior_fixture = acceptance.suite_paths(tier)[f"retained_{tier.split('-')[1]}"]
        prior_cases.extend(json.loads(prior_fixture.read_text(encoding="utf-8")))

    prior_goals = {case["goal"] for case in prior_cases}
    prior_purposes = {case["expect"][3] for case in prior_cases if case["expect"] is not None}
    assert v4_goals.isdisjoint(prior_goals)
    assert v4_purposes.isdisjoint(prior_purposes)


def test_v4_claim_lock_is_independent_and_rejects_second_run(tmp_path):
    v1 = tmp_path / "formal-retained-live.claim.json"
    v2 = tmp_path / "formal-v2-retained-live.claim.json"
    v3 = tmp_path / "formal-v3-retained-live.claim.json"
    v4 = tmp_path / "formal-v4-retained-live.claim.json"
    for prior in (v1, v2, v3):
        prior.write_text('{"manifest_sha256":"prior"}', encoding="utf-8")

    acceptance.claim_formal(v4, "v4-manifest", {"retained_v4": "v4-hash"})
    saved = v4.read_bytes()
    with pytest.raises(SystemExit, match="already claimed"):
        acceptance.claim_formal(v4, "v4-second", {"retained_v4": "other"})
    assert v4.read_bytes() == saved
    for prior in (v1, v2, v3):
        assert prior.read_text(encoding="utf-8") == '{"manifest_sha256":"prior"}'


def test_v4_budget_ledger_enforces_call_cap_fee_cap_and_round_cap(tmp_path):
    call_path = tmp_path / "call-cap" / "formal-v4-budget.json"
    journal(call_path).update(claim=True)
    for _ in range(150):
        reserve(call_path, "0.008")
    saved_calls = json.loads(call_path.read_bytes())
    assert saved_calls["calls"] == 150
    assert Decimal(saved_calls["reserved_usd"]) == Decimal("1.20")
    with pytest.raises(ApprovalError) as exc_call:
        reserve(call_path, "0.008")
    assert (exc_call.value.status, exc_call.value.detail) == (409, "smoke_budget_exhausted")

    fee_path = tmp_path / "fee-cap" / "formal-v4-budget.json"
    journal(fee_path).update(claim=True)
    for _ in range(25):
        reserve(fee_path, "0.06")
    saved_fee = json.loads(fee_path.read_bytes())
    assert saved_fee["calls"] == 25
    assert Decimal(saved_fee["reserved_usd"]) == Decimal("1.50")
    with pytest.raises(ApprovalError) as exc_fee:
        reserve(fee_path, "0.06")
    assert (exc_fee.value.status, exc_fee.value.detail) == (409, "smoke_budget_exhausted")

    with pytest.raises(ApprovalError) as exc_round:
        reserve(fee_path, "0.06000001")
    assert (exc_round.value.status, exc_round.value.detail) == (
        409,
        "formal_round_reservation_exceeded",
    )


async def test_v4_guard_product_and_tester_share_ledger_limits(tmp_path, monkeypatch):
    class FakeProductModel(ConfiguredModel):
        def __init__(self, rate):
            self._rate = rate

        def reservation(self, context):
            return self._rate

    async def fake_complete(self, context):
        return "ok"

    monkeypatch.setattr(ConfiguredModel, "complete", fake_complete)

    # Combined calls hit 150.
    call_ledger = tmp_path / "shared-calls" / "formal-v4-budget.json"
    journal(call_ledger).update(claim=True)
    for _ in range(149):
        reserve(call_ledger, "0.008")
    guard_product(call_ledger)
    assert await FakeProductModel("0.008").complete({}) == "ok"
    with pytest.raises(ApprovalError) as exc_call:
        reserve(call_ledger, "0.008")
    assert (exc_call.value.status, exc_call.value.detail) == (409, "smoke_budget_exhausted")
    assert json.loads(call_ledger.read_bytes())["calls"] == 150

    # Combined USD hits 1.50.
    monkeypatch.setattr(ConfiguredModel, "complete", fake_complete)
    fee_ledger = tmp_path / "shared-fee" / "formal-v4-budget.json"
    journal(fee_ledger).update(claim=True)
    for _ in range(24):
        reserve(fee_ledger, "0.06")
    guard_product(fee_ledger)
    assert await FakeProductModel("0.06").complete({}) == "ok"
    with pytest.raises(ApprovalError) as exc_fee:
        await FakeProductModel("0.008").complete({})
    assert (exc_fee.value.status, exc_fee.value.detail) == (409, "smoke_budget_exhausted")
    saved = json.loads(fee_ledger.read_bytes())
    assert saved["calls"] == 25 and Decimal(saved["reserved_usd"]) == Decimal("1.50")


def test_v4_product_budget_settings_make_configured_model_ready():
    provider = SimpleNamespace(
        name="synthetic",
        model="gpt-6.2-sol",
        base_url="https://example.invalid",
        api_key=SimpleNamespace(get_secret_value=lambda: "synthetic"),
        input_usd_per_million=Decimal("1"),
        output_usd_per_million=Decimal("2"),
    )
    settings = SimpleNamespace(
        planning_providers=[provider],
        assistant_model_enabled=True,
        assistant_budget_id="procurement-formal-v4",
        assistant_budget_usd=Decimal("1.50"),
        assistant_round_usd=Decimal("0.06"),
        assistant_budget_unlimited=False,
    )
    model = ConfiguredModel(settings)
    assert model.readiness() is None
    assert not model.uncapped()


def test_bind_service_socket_writes_live_non_colliding_ports(tmp_path):
    port_file_a = tmp_path / "runtime" / "C04-supplier.port"
    port_file_b = tmp_path / "runtime" / "C04-api.port"
    sock_a = bind_service_socket(0, port_file_a)
    sock_b = bind_service_socket(0, port_file_b)
    try:
        port_a = int(port_file_a.read_text(encoding="utf-8"))
        port_b = int(port_file_b.read_text(encoding="utf-8"))
        assert port_a > 0 and port_b > 0 and port_a != port_b
        assert port_a == sock_a.getsockname()[1]
        assert port_b == sock_b.getsockname()[1]
        assert not port_file_a.with_name(port_file_a.name + ".tmp").exists()
        assert not port_file_b.with_name(port_file_b.name + ".tmp").exists()
        with socket.create_connection(("127.0.0.1", port_a), timeout=2):
            pass
    finally:
        sock_a.close()
        sock_b.close()
