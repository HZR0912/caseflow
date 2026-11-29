"""Reproducible isolated inventory demo: actual APIs, PostgreSQL and OPA."""

import subprocess
import sys


def main():
    subprocess.run(
        [
            sys.executable,
            "-m",
            "scripts.verify_integration",
            "tests/test_asset_inventory_integration.py",
            "-q",
            "--tb=short",
        ],
        check=True,
    )


if __name__ == "__main__":
    main()
