"""Declare and run complete affected modules, with a deduplicated node inventory."""

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "tmp/d9-20261109"


def modules():
    prefixes = (
        "test_d",
        "test_p5",
        "test_p6",
        "test_p7",
        "test_p8",
        "test_stage_",
        "test_approval",
        "test_background",
        "test_execution",
        "test_mockcorp",
        "test_reconciliation",
        "test_access_lifecycle",
        "test_asset",
        "test_mcp",
        "test_authorization",
        "test_role_scope",
        "test_preview_authorization",
        "test_parent",
        "test_p0_p1",
        "test_p3",
        "test_p4",
    )
    return sorted(
        str(p.relative_to(ROOT)).replace("\\", "/")
        for p in (ROOT / "tests").glob("test_*.py")
        if p.name.startswith(prefixes)
    )


def main():
    paths = modules()
    collect = subprocess.run(
        [sys.executable, "-m", "pytest", *paths, "-m", "integration", "--collect-only", "-q"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    inventory = dict(
        modules=paths,
        collect_exit=collect.returncode,
        unique_nodeids=sorted(set(x for x in collect.stdout.splitlines() if "::test_" in x)),
    )
    with (OUT / (os.environ.get("CASEFLOW_D9_BATCH", "regression") + "-selection.json")).open(
        "x", encoding="utf-8"
    ) as out:
        json.dump(inventory, out, indent=2)
    assert collect.returncode == 0, collect.stderr + collect.stdout
    print("Declared unique integration nodes:", len(inventory["unique_nodeids"]), flush=True)
    raise SystemExit(
        subprocess.call(
            [
                sys.executable,
                "-m",
                "scripts.verify_integration",
                *paths,
                "-m",
                "integration",
                "-q",
                "--tb=short",
            ],
            cwd=ROOT,
        )
    )


if __name__ == "__main__":
    main()
