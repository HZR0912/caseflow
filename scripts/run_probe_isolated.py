"""Run an arbitrary script against a fresh isolated database, then drop it.

Mirrors scripts/verify_integration.py, but executes a python script instead of pytest,
so ad-hoc reproduction probes never touch the demo database.
"""

import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import psycopg
from apps.api.settings import get_settings
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

ROOT = Path(__file__).resolve().parent.parent


def main():
    script = sys.argv[1]
    url = get_settings().database_url.replace("postgresql+psycopg://", "postgresql://")
    params = conninfo_to_dict(url)
    name = "caseflow_verify_" + uuid4().hex
    admin = make_conninfo(**{**params, "dbname": "postgres"})
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        scoped = urlunsplit(urlsplit(url)._replace(path="/" + name))
        env = {**os.environ, "DATABASE_URL": scoped}
        subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            env=env,
            check=True,
            cwd=ROOT,
            capture_output=True,
        )
        subprocess.run(
            [sys.executable, script],
            env={**env, "PYTHONPATH": str(ROOT)},
            check=True,
            cwd=ROOT,
        )
    finally:
        with psycopg.connect(admin, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))
        print("Isolated probe database removed.")


if __name__ == "__main__":
    main()
