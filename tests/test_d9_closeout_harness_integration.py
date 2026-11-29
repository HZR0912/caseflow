"""Zero-fee verification of additional D9 evidence assertions, not a model task."""

from uuid import uuid4

import pytest

from tests.d9_model_eval import procurement_preview, reject_previous_confirmation
from tests.test_d2_assistant_integration import new, ok, post
from tests.test_p0_p1_http_closure import closed, opa_server
from tests.test_p7_procurement_integration import procurement, quote

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration


async def test_evidence_harness_old_confirmation_and_quantity_preview(procurement):
    c = procurement
    sid = await new(c, "procurement", who="hr")
    before = c["store"].snapshot(c["tenant"])
    old_plan = confirmation = None
    for quantity, version in [(1, 0), (2, 2)]:
        ok(
            await post(
                c,
                f"/{sid}/turns",
                dict(
                    turn_key=str(uuid4()),
                    expected_version=version,
                    content=f"{quantity}席持续集成，用于研发构建",
                ),
                "hr",
            )
        )
        if quantity == 2:
            await reject_previous_confirmation(c, sid, old_plan, confirmation, "hr")
        draft = dict(
            procurement_draft=dict(
                quantity=quantity,
                purpose="研发构建",
                item_ids=["ci-seat"],
            )
        )
        p = await procurement_preview(
            c, sid, draft, ok(await quote(c, "ci-seat", quantity, "hr")), "hr"
        )
        assert p["preview"]["ready_for_approval"]
        if quantity == 1:
            old_plan = p
            confirmation = ok(
                await post(
                    c,
                    f"/{sid}/confirmations",
                    dict(
                        confirmation_key=str(uuid4()),
                        expected_version=p["version"],
                        revision=p["revision"],
                        proposal_digest=p["proposal_digest"],
                    ),
                    "hr",
                )
            )
        else:
            assert p["revision"] == old_plan["revision"] + 1
            await reject_previous_confirmation(c, sid, old_plan, confirmation, "hr")
        assert c["store"].snapshot(c["tenant"]) == before
