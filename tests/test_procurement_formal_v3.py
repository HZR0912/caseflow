import json

import pytest
from core.errors import ApprovalError
from scripts import procurement_conversation_acceptance as acceptance
from scripts import procurement_conversation_acceptance_tester as tester
from scripts.procurement_formal_budget import journal, reserve

from tests.formal_suite_fixture import suite_paths_with_synthetic_core


def test_v3_requires_a_full_new_bank(tmp_path):
    ids = acceptance.planned_ids("formal-v3", "model-enabled", [])
    assert ids == acceptance.CORE_IDS + [f"F{i:02}" for i in range(1, 13)]
    paths = suite_paths_with_synthetic_core("formal-v3", tmp_path)
    cases, hashes = acceptance.load_suite(paths)
    assert list(cases) == ids
    assert acceptance.load_suite(paths, hashes)[1] == hashes
    goals = {cases[i]["goal"] for i in ids[6:]}
    assert len(goals) == 12
    # The sealed file is provenance; the formal loader takes D goals from this bank.
    assert goals.isdisjoint(
        tester.dynamic_case(case_id)["goal"] for case_id in acceptance.RETAINED_IDS
    )
    old, _ = acceptance.load_suite(suite_paths_with_synthetic_core("formal-v2", tmp_path))
    assert goals.isdisjoint(c.get("goal") for c in old.values())
    with pytest.raises(ValueError):
        acceptance.planned_ids("formal-v3", "rules-only", [])


def test_v3_call_cap_and_fee_cap_are_independent(tmp_path):
    for rate, limit in [("0.008", 90), ("0.06", 13)]:
        folder = tmp_path / rate
        folder.mkdir()
        path = folder / "formal-v3-budget.json"
        journal(path).update(claim=True)
        for _ in range(limit):
            reserve(path, rate)
        with pytest.raises(ApprovalError):
            reserve(path, rate)
        assert json.loads(path.read_bytes())["calls"] == limit
