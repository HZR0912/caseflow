import httpx
from core.tools import stage_provider


def test_stage_provider_opa_client_ignores_environment_proxy(monkeypatch):
    created = {}

    class DirectClient:
        def __init__(self, **kwargs):
            created.update(kwargs)

        def close(self):
            return None

    monkeypatch.setattr(httpx, "Client", DirectClient)

    client = stage_provider._local_http_client()

    assert isinstance(client, DirectClient)
    assert created == {"trust_env": False}
