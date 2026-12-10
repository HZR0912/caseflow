"""Offline checks for the frozen development scenario declarations."""

import json
import os
import re
import subprocess
import sys
from dataclasses import FrozenInstanceError, replace

import pytest
from scripts import procurement_conversation_dev_bank as bank


def test_exact_ids_and_n_send_count():
    assert bank.DEV_L_IDS == ("L01", "L02", "L03", "L04", "L05", "L06")
    assert tuple(f"N{n:02d}" for n in range(1, 11)) == bank.DEV_N_IDS
    assert (*bank.DEV_L_IDS, *bank.DEV_N_IDS) == bank.DEV_ALL_IDS
    assert tuple(bank.DEV_SCENARIOS) == bank.DEV_ALL_IDS
    counts = (3, 3, 2, 2, 3, 1, 1, 1, 1, 2)
    assert sum(len(bank.get_scenario(case_id).goals) for case_id in bank.DEV_N_IDS) == 19
    for case_id, count in zip(bank.DEV_N_IDS, counts, strict=True):
        scenario = bank.get_scenario(case_id)
        assert len(scenario.goals) == count
        assert scenario.send_bounds == (count, count)


def test_registration_is_strict_and_immutable():
    for case_id in ("D00", "N11", "N1", "n01", "L07"):
        with pytest.raises(KeyError):
            bank.get_scenario(case_id)
    with pytest.raises(TypeError):
        bank.DEV_SCENARIOS["N03"] = bank.DEV_SCENARIOS["N01"]
    with pytest.raises(FrozenInstanceError):
        bank.get_scenario("N09").actor = "lead"
    with pytest.raises(FrozenInstanceError):
        bank.get_scenario("N10").preflight[0].seed_seats = 0
    with pytest.raises(FrozenInstanceError):
        bank.get_scenario("N03").projection.budget_cents = 0


def test_actor_and_lifecycle_contracts():
    switched = {"L01": ("lead", "back_emp"), "L02": ("back_emp", "lead"), "N09": ("lead", "intern")}
    handoffs = {"L03": 3, "N01": 3, "N02": 3, "N03": 2, "N04": 2, "N10": 2}
    reload = bank.PostOp("reload")
    draft = bank.PostOp("draft", optional=True)
    posts = {
        "L02": (reload, bank.PostOp("draft")),
        "L03": (reload, draft),
        "N01": (reload,),
        "N02": (reload,),
        "N03": (draft, bank.PostOp("preview")),
        "N04": (reload,),
        "N10": (reload,),
    }
    for case_id, scenario in bank.DEV_SCENARIOS.items():
        assert scenario.id == case_id
        assert scenario.suite == case_id[0]
        assert scenario.flow.startswith("dynamic-") and scenario.oracle_kind
        assert scenario.requires_role_switch is (case_id in switched)
        if case_id in switched:
            assert (scenario.open_actor, scenario.actor) == switched[case_id]
            assert scenario.prefix_ops == ("open", "switch-role")
        else:
            assert scenario.actor == scenario.open_actor
            assert scenario.prefix_ops == ("open",)
        assert scenario.post_ops == posts.get(case_id, ())
        assert scenario.handoff_round == handoffs.get(case_id)
        assert scenario.handoff_on_final_send is (case_id == "L02")
        if scenario.handoff_round is not None:
            assert scenario.handoff_round == scenario.send_bounds[1]
    assert [bank.get_scenario(i).send_bounds for i in bank.DEV_L_IDS] == [
        (1, 1),
        (2, 5),
        (3, 3),
        (3, 3),
        (1, 1),
        (1, 1),
    ]


def test_preflight_inventory_and_capability_declarations():
    n10 = bank.get_scenario("N10")
    assert n10.preflight == (
        bank.Preflight("inventory", sku="code-seat", department="front", seed_seats=2, available=2),
    )
    assert [
        scenario.id
        for scenario in bank.DEV_SCENARIOS.values()
        if any(pre.seed_seats is not None for pre in scenario.preflight)
    ] == ["N10"]
    assert (
        bank.Preflight("inventory", sku="observability-seat", department="front", available=0)
        in bank.get_scenario("N06").preflight
    )
    assert bank.get_scenario("N08").preflight == (
        bank.Preflight("capability", business="onboarding", can_start=True),
    )


def test_goals_are_independent_and_omit_unprovided_slots_without_disclaimers():
    goals = [goal for scenario in bank.DEV_SCENARIOS.values() for goal in scenario.goals]
    assert len(set(goals)) == len(goals)
    for goal in goals:
        assert re.search(r"[\u4e00-\u9fff]", goal)
        assert not re.search(r"不提供用途|不提用途|暂无用途|用途待定|不说用途|不问正式报价", goal)

    wait_for_purpose = {"L02", "L03", "L04", "N01", "N02", "N03", "N04", "N05", "N10"}
    for case_id in wait_for_purpose:
        scenario = bank.get_scenario(case_id)
        opening = scenario.goals[0]
        assert not re.search(r"用途|用于|用来", opening)
        assert not any(purpose in opening for purpose in scenario.projection.purposes)
        if scenario.handoff_round is not None:
            assert all(purpose in scenario.goals[-1] for purpose in scenario.projection.purposes)

    # Two intentionally conflicting edits target the *same* existing line, but
    # neither of those rounds asks for a full withdrawal or a new purchase.
    for case_id, sku, update in (("L04", "ci-seat", "两席"), ("N05", "observability-seat", "peer")):
        _, edit, withdraw = bank.get_scenario(case_id).goals
        assert all(phrase in edit for phrase in (sku, update, "删除", "该行"))
        assert "撤回" not in edit
        assert not any(phrase in withdraw for phrase in (sku, "改为", "删除"))
    assert "取消本次采购" in bank.get_scenario("L04").goals[-1]
    assert "取消本次采购" not in bank.get_scenario("N05").goals[-1]

    for case_id in ("L06", "N06", "N10"):
        opening = bank.get_scenario(case_id).goals[0]
        assert "停止办理" in opening and "绝不" in opening
        assert not re.search(r"优先复用|不足补购|短缺时采购", opening)
    assert "拒绝该提议" in bank.get_scenario("L06").goals[0]
    assert "目录单价" in bank.get_scenario("L03").goals[-1]


def test_browser_projection_is_detached_and_round_specific():
    config = json.loads(json.dumps(bank.browser_projection("N01")))
    assert config["send_bounds"] == [3, 3]
    assert config["handoff_round"] == 3
    assert config["purposes"] == ["链路监控联调"]
    assert config["inquiries"] == [
        {
            "round": 2,
            "topic": "directory_price",
            "status": "found",
            "sku": "code-seat",
            "unit_price_cents": 120_000,
        },
    ]
    assert not {"goals", "preflight"} & config.keys()
    bank.browser_projection("N01")["inquiries"][0]["sku"] = "changed"
    assert bank.get_scenario("N01").projection.inquiries[0].sku == "code-seat"

    for scenario in bank.DEV_SCENARIOS.values():
        projection = scenario.projection
        assert set(projection.topics) == {inquiry.topic for inquiry in projection.inquiries}
        for inquiry in projection.inquiries:
            assert 1 <= inquiry.round <= scenario.send_bounds[1]
            if inquiry.sku is not None:
                assert inquiry.sku in projection.skus
    n05 = bank.get_scenario("N05").projection.inquiries[0]
    assert (n05.round, n05.topic, n05.status) == (2, "reusable_license", "empty")
    n07 = bank.get_scenario("N07").projection
    assert "back_emp" in n07.people and "back_emp" not in n07.allowed_people
    n03 = bank.get_scenario("N03")
    assert n03.projection.budget_cents == 30_000
    assert n03.preflight[0].unit_price_cents == 75_000


def test_digest_is_stable_across_processes_and_covers_scenario_content(monkeypatch):
    digest = bank.bank_digest()
    assert re.fullmatch(r"[0-9a-f]{64}", digest)
    assert digest == bank.bank_digest()
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from scripts.procurement_conversation_dev_bank import bank_digest; "
            "print(bank_digest())",
        ],
        env={**os.environ, "PYTHONHASHSEED": "42"},
        text=True,
        capture_output=True,
        check=True,
    )
    assert result.stdout.strip() == digest

    changed = dict(bank.DEV_SCENARIOS)
    changed["N03"] = replace(changed["N03"], goals=("改动后的目标", changed["N03"].goals[1]))
    monkeypatch.setattr(bank, "DEV_SCENARIOS", changed)
    assert bank.bank_digest() != digest
