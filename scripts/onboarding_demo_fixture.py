"""Pre-launch PostgreSQL fixtures for the onboarding process demos."""

import os
import re
import subprocess
import sys
from contextlib import contextmanager
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import psycopg
from apps.mockcorp.models import MockSettings
from apps.mockcorp.service import MockCorp
from apps.mockcorp.store import PostgresStore
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo


@contextmanager
def onboarding_demo_database(database_url):
    url = database_url.replace("postgresql+psycopg://", "postgresql://")
    admin = make_conninfo(**{**conninfo_to_dict(url), "dbname": "postgres"})
    name = "caseflow_verify_" + uuid4().hex
    isolated_url = urlunsplit(urlsplit(url)._replace(path="/" + name))
    if conninfo_to_dict(isolated_url).get("dbname") != name:
        raise ValueError("Onboarding demo database URL must resolve to its disposable database")
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        os_keys = {"PATH", "HOME", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR"}
        env = {key: value for key, value in os.environ.items() if key.upper() in os_keys}
        subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            env={**env, "DATABASE_URL": isolated_url, "PYTHONUTF8": "1"},
            check=True,
        )
        yield isolated_url
    finally:
        with psycopg.connect(admin, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


def seed_onboarding_resources(database_url, tenant, *, project_name, code_seat_limit=None):
    database = conninfo_to_dict(database_url).get("dbname", "")
    if not re.fullmatch(r"caseflow_verify_[0-9a-f]{32}", database):
        raise ValueError("Onboarding demo seed requires a disposable verification database")
    config = (
        MockSettings(_env_file=None, code_seat_limit=code_seat_limit)
        if code_seat_limit is not None
        else MockSettings(_env_file=None)
    )
    supplier = MockCorp(PostgresStore(database_url, config), config)

    def seed(operation, payload):
        reply = supplier.execute(tenant, operation, payload, key=uuid4().hex, actor="demo-fixture")
        if reply.status >= 400:
            raise RuntimeError(f"Demo fixture failed: {operation} ({reply.status})")
        return reply.body["result"]["id"]

    return (
        seed("code.create_repo", {"name": "frontend"}),
        seed("ticket.create_project", {"key": "ONBOARD", "name": project_name}),
    )
