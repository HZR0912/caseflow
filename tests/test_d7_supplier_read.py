"""Read-only finance endpoints classify supplier transport failure as unavailable."""

from types import SimpleNamespace

import httpx
import pytest
from apps.api.procurement import account, ledger
from core.errors import ApprovalError


@pytest.mark.parametrize("endpoint", [account, ledger])
@pytest.mark.parametrize("failure", [httpx.ConnectError, httpx.ReadTimeout])
async def test_finance_read_transport_error_is_unavailable(endpoint, failure):
    async def unavailable(request):
        raise failure("D7 injected transport failure", request=request)

    class Authorized:
        async def require(self, subject, action):
            assert action == "money.read_ledger"

    async with httpx.AsyncClient(transport=httpx.MockTransport(unavailable)) as client:
        access = SimpleNamespace(client=client, base_url="http://supplier", bearer="Bearer test")
        kwargs = dict(after_id=0, limit=2) if endpoint is ledger else {}
        with pytest.raises(ApprovalError) as error:
            await endpoint(access=access, subject=None, service=Authorized(), **kwargs)
        assert error.value.status == 503
        assert error.value.detail == "procurement_ledger_unavailable"
