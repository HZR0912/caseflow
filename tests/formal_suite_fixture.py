import json

from scripts import procurement_conversation_acceptance as acceptance


def suite_paths_with_synthetic_core(tier, tmp_path):
    paths = acceptance.suite_paths(tier)
    core = tmp_path / "core.json"
    core.write_text(
        json.dumps([{"id": case_id} for case_id in acceptance.CORE_IDS]), encoding="utf-8"
    )
    paths["core"] = core
    return paths
