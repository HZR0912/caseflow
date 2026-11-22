"""Run database tests in a new isolated database, then remove only that database."""

import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import psycopg
from _pytest.config import get_config
from apps.api.settings import get_settings
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo


def pytest_args(args):
    if "--all-integration" in args:
        return [arg for arg in args if arg != "--all-integration"] or ["-m", "integration", "-q"]

    # Parse core pytest options without collecting tests or loading project conftests.
    # For example, the file in `--ignore file.py` is not a collection target.
    options, unknown = get_config()._parser.parse_known_and_unknown_args(args)
    targets = [Path(node.split("::", 1)[0]) for node in options.file_or_dir]
    if unknown or not targets or not all(p.is_file() for p in targets):
        raise SystemExit(
            "Select test files or nodes, e.g. python -m scripts.verify_integration "
            "tests/test_t12_revision_integration.py -q; use --all-integration for a full run."
        )
    return args


def main():
    args = pytest_args(sys.argv[1:])
    url = get_settings().database_url.replace("postgresql+psycopg://", "postgresql://")
    params = conninfo_to_dict(url)
    name = "caseflow_verify_" + uuid4().hex
    admin = make_conninfo(**{**params, "dbname": "postgres"})
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    print("Isolated verification database created:", name, flush=True)
    try:
        env = {**os.environ, "DATABASE_URL": urlunsplit(urlsplit(url)._replace(path="/" + name))}
        for target in ("head", "base", "head"):
            command = "downgrade" if target == "base" else "upgrade"
            subprocess.run([sys.executable, "-m", "alembic", command, target], env=env, check=True)
        subprocess.run(
            [sys.executable, "-m", "pytest", *args],
            env=env,
            check=True,
        )
    finally:
        with psycopg.connect(admin, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))
        print("Isolated verification database removed.")


if __name__ == "__main__":
    main()
