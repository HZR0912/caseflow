"""Check the real processes reach the shared W7/W12 seed boundary."""

import os
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

import psycopg
import pytest
from scripts import w7_execution_demo

from tests.test_p0_p1_http_closure import opa_server  # noqa: F401

pytestmark = pytest.mark.integration


def test_demo_bootstrap_seeds_resources_without_opening_supplier_writes(
    opa_server,  # noqa: F811
    monkeypatch,
):
    parent_url = os.environ["DATABASE_URL"]
    monkeypatch.setenv("OPA_URL", opa_server)

    def check_initialized(**ctx):
        supplier_url = f"http://127.0.0.1:{ctx['mock'].args[-1]}"
        headers = {"Authorization": "Bearer " + ctx["tokens"]["requester"]}
        client = ctx["client"]
        state = client.get(supplier_url + "/v1/state", headers=headers).raise_for_status().json()
        assert state["repos"][ctx["repo"]]["name"] == "frontend"
        assert state["projects"][ctx["project"]]["key"] == "ONBOARD"
        assert len(state["repos"]) == len(state["projects"]) == 1

        denied = client.post(
            supplier_url + "/v1/code/repos",
            headers={**headers, "Idempotency-Key": uuid4().hex},
            json={"name": "unexpected"},
        )
        assert denied.status_code == 403
        assert denied.json()["detail"] == "provider_write_requires_service_identity"
        database = urlsplit(ctx["database_url"]).path.removeprefix("/")
        assert database.startswith("caseflow_verify_")
        assert ctx["database_url"] != parent_url
        return database

    args = SimpleNamespace(serve=False)
    database = w7_execution_demo.run(args, scenario=check_initialized)
    with psycopg.connect(parent_url) as conn:
        row = conn.execute("SELECT 1 FROM pg_database WHERE datname=%s", (database,)).fetchone()
        assert row is None
