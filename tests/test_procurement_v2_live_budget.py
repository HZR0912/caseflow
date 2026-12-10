"""Tests for the isolated live acceptance budget ledger."""

import json
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import pytest
from core.errors import ApprovalError
from scripts import procurement_v2_live_budget as budget
from scripts.procurement_v2_live_budget import (
    MAX_CALLS,
    MAX_USD,
    guard_live_product,
    read_live_budget,
    reserve_live_call,
)


def test_reservations_accumulate_calls_usd_and_labels(tmp_path):
    path = tmp_path / "budget.json"

    first = reserve_live_call(path, "0.25", label="probe")
    second = reserve_live_call(path, Decimal("0.75"), label="repair")

    assert first["calls"] == 1
    assert second["calls"] == 2
    assert Decimal(second["reserved_usd"]) == Decimal("1.00")
    assert second["reservations"] == [
        {"call": 1, "usd": "0.25", "label": "probe"},
        {"call": 2, "usd": "0.75", "label": "repair"},
    ]
    assert read_live_budget(path) == second


def test_usd_cap_is_checked_atomically(tmp_path):
    path = tmp_path / "budget.json"
    assert Decimal(reserve_live_call(path, MAX_USD)["reserved_usd"]) == Decimal("40.00")

    with pytest.raises(ApprovalError, match="live_budget_exhausted"):
        reserve_live_call(path, "0.01")

    assert read_live_budget(path)["calls"] == 1


def test_call_cap_is_checked(tmp_path):
    path = tmp_path / "budget.json"
    # Seed a near-cap ledger; exercise the last write and denial without 2,000 fsyncs.
    near_cap = budget._initial(path)
    near_cap["calls"] = MAX_CALLS - 1
    near_cap["reservations"] = [
        {"call": n, "usd": "0", "label": "live-call"} for n in range(1, MAX_CALLS)
    ]
    path.write_text(json.dumps(near_cap), encoding="utf-8")
    assert reserve_live_call(path, 0)["calls"] == 2000
    before = path.read_bytes()

    with pytest.raises(ApprovalError, match="live_budget_exhausted"):
        reserve_live_call(path, 0)
    assert path.read_bytes() == before

    saved = read_live_budget(path)
    assert saved["calls"] == MAX_CALLS
    assert saved["reserved_usd"] == "0"


def test_concurrent_reservations_cannot_exceed_cap(tmp_path):
    path = tmp_path / "budget.json"
    reserve_live_call(path, "39.98")

    def try_reserve(_):
        try:
            return reserve_live_call(path, "0.01")["calls"]
        except ApprovalError as error:
            assert str(error) == "live_budget_exhausted"
            return None

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(try_reserve, range(4)))
    assert sorted(n for n in results if n is not None) == [2, 3]
    assert Decimal(read_live_budget(path)["reserved_usd"]) == MAX_USD


async def test_product_guard_reserves_before_transport_and_blocks_when_exhausted(
    tmp_path, monkeypatch
):
    from core.assistant.model import ConfiguredModel

    path = tmp_path / "budget.json"
    reserve_live_call(path, "39.99")

    class FakeProduct:
        def reservation(self, context):
            return context

    async def complete(self, context):
        assert read_live_budget(path)["reservations"][-1]["label"] == "sut-product"
        return "sent"

    monkeypatch.setattr(ConfiguredModel, "complete", complete)
    guard_live_product(path)
    assert await ConfiguredModel.complete(FakeProduct(), "0.01") == "sent"
    with pytest.raises(ApprovalError, match="live_budget_exhausted"):
        await ConfiguredModel.complete(FakeProduct(), "0.01")


@pytest.fixture
def extension_path(tmp_path, monkeypatch):
    path = tmp_path / budget.EXTENSION_PATH.name
    monkeypatch.setattr(budget, "EXTENSION_PATH", path)
    return path


def test_extension_path_is_distinct_from_original_and_has_distinct_sidecars():
    assert budget.DEFAULT_PATH.with_name("budget_phase2_ext.json") == budget.EXTENSION_PATH
    assert budget.EXTENSION_PATH.is_absolute()
    for suffix in (".lock", ".new"):
        assert budget.EXTENSION_PATH.with_suffix(suffix) != budget.DEFAULT_PATH.with_suffix(suffix)


def test_extension_call_boundary_and_zero_price_floor(extension_path, monkeypatch):
    monkeypatch.chdir(extension_path.parent)
    initial = read_live_budget(extension_path.name)
    assert (initial["budget_id"], initial["max_calls"], initial["cap_usd"]) == (
        "procurement-v2-phase2-ext",
        2000,
        "40.00",
    )
    assert not extension_path.exists()
    # Seed the near-cap ledger to exercise the last reservation without 2,000 fsyncs.
    initial["calls"] = 1999
    initial["reserved_usd"] = "15.992"
    initial["reservations"] = [
        {"call": n, "usd": "0.008", "label": "sut-product"} for n in range(1, 2000)
    ]
    extension_path.write_text(json.dumps(initial), encoding="utf-8")
    reserve_live_call(extension_path, 0, label="sut-product")
    saved = read_live_budget(extension_path)
    assert saved["calls"] == 2000
    assert Decimal(saved["reserved_usd"]) == Decimal("16.000")
    assert all(r["usd"] == "0.008" for r in saved["reservations"])
    before = extension_path.read_bytes()
    with pytest.raises(ApprovalError, match="live_budget_exhausted"):
        reserve_live_call(extension_path, 0)
    assert extension_path.read_bytes() == before


async def test_extension_usd_boundary_and_blocked_transport(extension_path, monkeypatch):
    from core.assistant.model import ConfiguredModel

    sent = []

    async def complete(self, context):
        sent.append(context)

    monkeypatch.setattr(ConfiguredModel, "complete", complete)
    guard_live_product(extension_path)
    saved = reserve_live_call(extension_path, "39.991999999")
    assert saved["reservations"][-1]["usd"] == "39.992"

    class FakeProduct:
        def reservation(self, context):
            return 0

    product = FakeProduct()
    await ConfiguredModel.complete(product, "at-cap")
    assert Decimal(read_live_budget(extension_path)["reserved_usd"]) == Decimal("40.00")
    before = extension_path.read_bytes()
    with pytest.raises(ApprovalError, match="live_budget_exhausted"):
        await ConfiguredModel.complete(product, "blocked")
    assert sent == ["at-cap"]
    assert extension_path.read_bytes() == before


def test_extension_concurrent_floor_reserves_atomically(extension_path):
    reserve_live_call(extension_path, "39.984")

    def try_reserve(_):
        try:
            return reserve_live_call(extension_path, 0)["calls"]
        except ApprovalError as error:
            assert str(error) == "live_budget_exhausted"
            return None

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(try_reserve, range(12)))
    assert sorted(n for n in results if n is not None) == [2, 3]
    saved = read_live_budget(extension_path)
    assert Decimal(saved["reserved_usd"]) == Decimal("40.00")
    assert [r["call"] for r in saved["reservations"]] == [1, 2, 3]


@pytest.mark.parametrize(
    ("key", "wrong"),
    [("budget_id", "procurement-v2-live-acceptance"), ("cap_usd", "2.00"), ("max_calls", 220)],
)
def test_extension_rejects_wrong_profile(extension_path, key, wrong):
    saved = reserve_live_call(extension_path, 0)
    saved[key] = wrong
    extension_path.write_text(json.dumps(saved), encoding="utf-8")
    before = extension_path.read_bytes()
    for operation in (read_live_budget, lambda path: reserve_live_call(path, 0)):
        with pytest.raises(ApprovalError, match="live_budget_configuration_changed"):
            operation(extension_path)
    assert extension_path.read_bytes() == before


def test_unknown_path_cannot_impersonate_or_rename_extension_ledger(extension_path):
    stranger = extension_path.parent / "unknown" / extension_path.name
    with pytest.raises(ApprovalError, match="live_budget_extension_path_forbidden"):
        reserve_live_call(stranger, 0)
    assert not stranger.parent.exists()
    reserve_live_call(extension_path, 0)
    renamed = extension_path.rename(extension_path.with_name("renamed.json"))
    before = renamed.read_bytes()
    for operation in (read_live_budget, lambda path: reserve_live_call(path, 0)):
        with pytest.raises(ApprovalError, match="live_budget_configuration_changed"):
            operation(renamed)
    assert renamed.read_bytes() == before


def test_existing_original_ledger_unchanged_by_extension(tmp_path, extension_path, monkeypatch):
    original = tmp_path / "budget.json"
    monkeypatch.setattr(budget, "DEFAULT_PATH", original)
    original.write_text(
        '{"budget_id":"procurement-v2-live-acceptance","cap_usd":"40.00","max_calls":2000,'
        '"calls":1,"reserved_usd":"0","launch_claimed":true,'
        '"reservations":[{"call":1,"usd":"0","label":"sut-product"}]}',
        encoding="utf-8",
    )
    before = original.read_bytes()
    assert read_live_budget() == json.loads(before)
    reserve_live_call(extension_path, 0)
    assert original.read_bytes() == before
    updated = reserve_live_call(None, 0)
    assert updated["calls"] == 2
    assert updated["reserved_usd"] == "0"
