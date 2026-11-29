"""Repeatable P2 business demonstration in a freshly created verification DB.

Uses real OPA, API routes, persistent MockCorp and the normal worker/executor.
No seed or migration is applied to the demo database. --faults adds process kills.
"""

import argparse
import subprocess
import sys


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--faults", action="store_true")
    args = parser.parse_args()
    tests = [
        "tests/test_stage_workflow_integration.py::test_two_gates_automatically_run_only_approved_steps",
        "tests/test_stage_workflow_integration.py::test_rejection_and_early_gate_never_invoke_unapproved_tools",
    ]
    if args.faults:
        tests.append(
            "tests/test_stage_workflow_integration.py::test_real_process_kill_and_scan_recovery"
        )
    subprocess.run(
        [sys.executable, "-m", "scripts.verify_integration", *tests, "-q", "-s", "--tb=short"],
        check=True,
    )


if __name__ == "__main__":
    main()
