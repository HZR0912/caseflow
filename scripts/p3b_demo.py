"""Repeatable real MCP/OPA/PostgreSQL demonstration in an isolated database."""

import subprocess
import sys


def main():
    subprocess.run(
        [
            sys.executable,
            "-m",
            "scripts.verify_integration",
            "tests/test_mcp_asset_integration.py::test_mcp_discovery_and_two_gate_asset_effects",
            "tests/test_mcp_asset_integration.py::test_mcp_process_exit_after_commit_recovers_original_receipt",
            "-v",
            "-s",
            "--tb=short",
        ],
        check=True,
    )


if __name__ == "__main__":
    main()
