"""Read-only database inventory; never removes pre-existing verification DBs."""

import json
import sys
from pathlib import Path

import psycopg
from apps.api.settings import get_settings
from psycopg.conninfo import conninfo_to_dict, make_conninfo


def main():
    params = conninfo_to_dict(get_settings().database_url)
    with psycopg.connect(make_conninfo(**{**params, "dbname": "postgres"})) as conn:
        names = [
            r[0]
            for r in conn.execute(
                "SELECT datname FROM pg_database WHERE datname LIKE 'caseflow_verify_%' "
                "ORDER BY datname"
            ).fetchall()
        ]
    with psycopg.connect(get_settings().database_url) as conn:
        version = conn.execute("SELECT version_num FROM alembic_version").fetchall()
    result = {"verification_databases": names, "configured_database_version": version}
    Path(sys.argv[1]).write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(f"Existing verification databases: {len(names)}; configured migration: {version}")


if __name__ == "__main__":
    main()
