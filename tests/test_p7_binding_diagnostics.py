"""Redacted comparison of the persisted stage grant; uses the real P7 fixture."""

from datetime import datetime

import pytest
from core.graph import stages
from core.graph.approval_service import digest
from core.tools import stage_provider

from tests.test_p0_p1_http_closure import closed, opa_server  # noqa: F401
from tests.test_p7_procurement_integration import (
    procurement,  # noqa: F401
)
from tests.test_p7_procurement_integration import (
    test_low_amount_freezes_one_gate_and_the_documented_threshold as low_amount,
)

pytestmark = pytest.mark.integration


async def test_redacted_persisted_grant(procurement, monkeypatch):  # noqa: F811
    original = stages.verify_runtime

    async def diagnostic(service, conn, row, gate, grant, **kwargs):
        fields = {
            "operations": set(grant.allowed_operations)
            == (
                {"approval.execute", "execution.run", "recovery.authorize"}
                | {s["operation"] for s in gate["contract"]["steps"].values()}
            ),
            "contract_digest": grant.contract_digest == digest(gate["contract"]),
            "steps": grant.steps == gate["contract"]["steps"],
            "resource_bindings": {
                k: v.model_dump(mode="json") for k, v in grant.resource_bindings.items()
            }
            == gate["contract"]["resource_bindings"],
            "quote_bindings": {
                k: v.model_dump(mode="json") for k, v in grant.quote_bindings.items()
            }
            == gate["contract"]["quote_bindings"],
            "tenant": grant.tenant == row["tenant"],
            "request": grant.request_id == row["id"],
            "plan_hash": grant.plan_hash == row["plan_hash"] == gate["contract"]["plan_hash"],
            "gate": grant.gate_id == grant.stage_id == gate["gate_id"],
            "signer": grant.approved_by == gate["decision"]["actor"],
            "requester": grant.authorized_by == row["requester"],
            "issued_at": datetime.fromisoformat(grant.issued_at) == gate["issued_at"],
            "expires_at": datetime.fromisoformat(grant.expires_at) == gate["expires_at"],
            "cipher_roundtrip": service.cipher.open_grant(
                gate["credential"],
                tenant=row["tenant"],
                request_id=row["id"],
                plan_hash=row["plan_hash"],
            )
            == grant,
            "decision_hash": gate["decision"].get("plan_hash") == row["plan_hash"],
            "decision_gate": gate["decision"].get("gate_id") == gate["gate_id"],
        }
        print("REDACTED_STAGE_BINDING", fields, "operations", sorted(grant.allowed_operations))
        assert all(fields.values()), {k: v for k, v in fields.items() if not v}
        for sid, binding in grant.quote_bindings.items():
            actual = binding.model_dump(mode="json")
            expected = gate["contract"]["quote_bindings"][sid]
            print(
                "REDACTED_QUOTE_FIELDS",
                {key: actual.get(key) == expected.get(key) for key in set(actual) | set(expected)},
            )
        try:
            return await original(service, conn, row, gate, grant, **kwargs)
        except Exception as exc:
            print("REDACTED_RUNTIME_FAILURE", type(exc).__name__, getattr(exc, "detail", "unknown"))
            raise

    monkeypatch.setattr(stages, "verify_runtime", diagnostic)
    monkeypatch.setattr(stage_provider, "verify_runtime", diagnostic)
    await low_amount(procurement)
