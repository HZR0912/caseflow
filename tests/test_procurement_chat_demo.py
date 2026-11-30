import subprocess
from secrets import token_urlsafe
from types import SimpleNamespace

import httpx
import pytest
from apps.api.settings import Settings
from core.tools.payload import PlanCipher
from cryptography.fernet import Fernet
from pydantic import SecretStr
from redis import Redis
from scripts import procurement_chat_demo as demo


class SupplierLaunchObserved(Exception):
    pass


async def test_company_auth_failure_never_publishes_candidate_readiness(tmp_path):
    from scripts.procurement_company_directory import PEOPLE

    active = tmp_path / "company-logins.md"
    active.write_bytes(b"previous private sheet")
    candidate = tmp_path / ("b" * 32)
    candidate.mkdir()
    (candidate / "api.port").write_text("62112", encoding="ascii")
    url = "http://127.0.0.1:62112"
    codes = {actor: token_urlsafe(24) for actor in PEOPLE}
    requests = []

    def denied(request):
        requests.append(request.url.path)
        return httpx.Response(401)

    async with httpx.AsyncClient(transport=httpx.MockTransport(denied)) as client:
        with pytest.raises(ValueError, match="Identity unavailable for employee_01"):
            await demo.activate_company_logins(client, candidate, url, codes, "disabled")

    assert requests == ["/v1/approval-requests/identity"]
    assert not (candidate / "ready.json").exists()
    assert active.read_bytes() == b"previous private sheet"


async def test_supplier_launch_can_load_the_fixture_execution_key(tmp_path, monkeypatch):
    key = Fernet.generate_key().decode()
    config = SimpleNamespace(
        opa_url="http://127.0.0.1:8181",
        auth_credentials=[
            SimpleNamespace(user_id="service", model_dump=lambda **_: {"user_id": "service"})
        ],
        execution_encryption_key=SecretStr(key),
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("EXECUTION_ENCRYPTION_KEY", raising=False)
    prefix = demo.DATABASE.removesuffix("postgres")
    monkeypatch.setenv("DATABASE_URL", prefix + "caseflow_verify_" + "a" * 32)
    monkeypatch.setenv("REDIS_URL", demo.REDIS)
    monkeypatch.setattr(Redis, "ping", lambda self: True)
    monkeypatch.setattr(Redis, "delete", lambda self, *keys: 0)

    def inspect_launch(argv, *, env, **kwargs):
        assert argv[-2:] == ["_child", "supplier"]
        with monkeypatch.context() as child:
            if "EXECUTION_ENCRYPTION_KEY" in env:
                child.setenv("EXECUTION_ENCRYPTION_KEY", env["EXECUTION_ENCRYPTION_KEY"])
            loaded = Settings(_env_file=None).execution_encryption_key.get_secret_value()
            PlanCipher(loaded)
            if loaded != key:
                pytest.fail("supplier did not load the fixture cipher key", pytrace=False)
        assert "PLANNING_PROVIDERS" not in env
        assert "CASEFLOW_DEMO_CONFIG" not in env
        raise SupplierLaunchObserved

    monkeypatch.setattr(subprocess, "Popen", inspect_launch)
    with pytest.raises(SupplierLaunchObserved):
        await demo.test_interactive_chat({"holder": [config]})
