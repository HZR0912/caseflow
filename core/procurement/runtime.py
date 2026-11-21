"""Re-check a frozen procurement approval against the supplier before execution.

Everything checked here is a *hard* precondition: the quote must still be valid,
the price list must not have moved, the balance must still cover the order, and
the approved total must still equal the plan. A failure is a business stop with a
named reason, never a silent re-pricing.
"""

from __future__ import annotations

from datetime import UTC, datetime

from core.errors import ApprovalError
from core.procurement import supplier
from core.procurement.policy import current_threshold
from core.procurement.revisions import approval_amount


async def verify(service, conn, row, *, client, base_url: str, bearer: str) -> None:
    procurement = (row["snapshot"] or {}).get("procurement")
    if not procurement:
        return
    if procurement.get("source_demand"):
        from core.procurement.onboarding import verify_demand

        await verify_demand(service, conn, row)
    if procurement.get("refund"):
        from core.procurement.refunds import verify as verify_refund

        await verify_refund(conn, row)
        return
    plan = service.cipher.open(row["execution_payload"], row["tenant"], row["id"])
    money_steps = [step for step in plan.steps if step.operation == "money.create_order"]
    if len(money_steps) != len(procurement["quotes"]):
        raise ApprovalError(409, "procurement_plan_quote_count_changed")
    expected_total = (
        (procurement.get("source_demand") or {}).get("total_cents", 0)
        if procurement.get("approval_total_cents") is None
        else 0
    )
    for step, quoted in zip(
        sorted(money_steps, key=lambda s: s.id), procurement["quotes"], strict=True
    ):
        if (
            step.arguments.get("quote") != quoted["quote"]
            or step.arguments.get("item") != quoted["item_id"]
            or step.arguments.get("quantity") != quoted["quantity"]
            or step.arguments.get("unit_price_cents") != quoted["unit_price_cents"]
        ):
            raise ApprovalError(409, "procurement_plan_quote_binding_changed")
        expected_total += quoted["unit_price_cents"] * quoted["quantity"]
    if expected_total != procurement["total_cents"]:
        raise ApprovalError(409, "procurement_plan_total_changed")

    # A price that moved after approval is not silently accepted: the requester has
    # to get a fresh quote and a fresh approval for the new amount.
    saved = await (
        await conn.execute("SELECT journal FROM execution_runs WHERE request_id=%s", (row["id"],))
    ).fetchone()
    entries = {e["step_id"]: e for e in (saved["journal"]["steps"] if saved else [])}
    remaining_total = 0
    pending_lines = []
    for step, quoted in zip(
        sorted(money_steps, key=lambda s: s.id), procurement["quotes"], strict=True
    ):
        entry = entries.get(step.id, {})
        if entry.get("status") == "succeeded":
            continue
        if entry.get("outcome_unknown"):
            # The worker must settle the original key before inspecting a new quote.
            raise ApprovalError(503, "procurement_receipt_reconciliation_required")
        if datetime.fromisoformat(quoted["valid_until"]) <= datetime.now(UTC):
            raise ApprovalError(409, "procurement_quote_expired_requote_required")
        fresh = await supplier.quote(
            client, base_url, bearer, quoted["item_id"], quoted["quantity"]
        )
        if fresh.unit_price_cents != quoted["unit_price_cents"]:
            raise ApprovalError(409, "procurement_price_changed_requote_required")
        if fresh.total_cents != quoted["total_cents"]:
            raise ApprovalError(409, "procurement_price_changed_requote_required")
        if fresh.catalog_version != quoted["catalog_version"]:
            raise ApprovalError(409, "procurement_price_changed_requote_required")
        if fresh.tenant != row["tenant"]:
            raise ApprovalError(403, "procurement_quote_tenant_mismatch")
        remaining_total += quoted["total_cents"]
        pending_lines.append(quoted)

    from core.procurement.constraints import reasons

    current_reviews = await reasons(
        conn, row["tenant"], procurement["department_id"], pending_lines
    )
    if set(current_reviews) - set(procurement.get("review_reasons", [])):
        raise ApprovalError(409, "procurement_current_team_rule_requires_new_business_confirmation")

    page = await supplier.ledger(client, base_url, bearer)
    balance = page.state_balance_cents
    if balance is None or balance < remaining_total:
        raise ApprovalError(409, "procurement_insufficient_funds")

    threshold, _version = await current_threshold(conn, row["tenant"])
    if approval_amount(procurement) >= threshold:
        finance = await (
            await conn.execute(
                "SELECT 1 FROM approval_gates WHERE request_id=%s AND gate_id='finance'",
                (row["id"],),
            )
        ).fetchone()
        if not finance:
            raise ApprovalError(409, "procurement_policy_reapproval_required")


async def recheck_rules(service, conn, row):
    """Append a missing finance gate; immutable snapshot and previous decisions survive."""
    from core.graph import stages
    from core.graph.approval_service import digest
    from psycopg.types.json import Jsonb

    context = row["snapshot"].get("procurement")
    if not context:
        return
    threshold, version = await current_threshold(conn, row["tenant"])
    entries = await stages.gates(conn, row["id"])
    need_finance = approval_amount(context) >= threshold and not any(
        g["gate_id"] == "finance" for g in entries
    )
    async with conn.transaction():
        await conn.execute("SELECT id FROM approval_requests WHERE id=%s FOR UPDATE", (row["id"],))
        await conn.execute(
            "INSERT INTO "
            "procurement_rule_checks(tenant,request_id,policy_version,threshold_cents,state) "
            "VALUES(%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
            (
                row["tenant"],
                row["id"],
                version,
                threshold,
                "finance_required" if need_finance else "existing_gates_retained",
            ),
        )
        if need_finance:
            plan = service.cipher.open(row["execution_payload"], row["tenant"], row["id"])
            tightened = {
                **context,
                "threshold_cents": threshold,
                "high_amount": True,
                "policy_version": version,
            }
            contract = stages.procurement_contracts(row, plan, tightened)[-1]
            contract["ordinal"] = max(g["ordinal"] for g in entries) + 1
            await conn.execute(
                "INSERT INTO "
                "approval_gates(request_id,gate_id,tenant,ordinal,contract,contract_digest,expires_at)"
                " VALUES(%s,'finance',%s,%s,%s,%s,%s)",
                (
                    row["id"],
                    row["tenant"],
                    contract["ordinal"],
                    Jsonb(contract),
                    digest(contract),
                    row["expires_at"],
                ),
            )
            await stages.event(
                conn,
                row,
                "rule_tightened:" + version,
                "additional_approval_required",
                gate_id="finance",
                policy_version=version,
                threshold_cents=threshold,
            )
        elif version != context["policy_version"]:
            await stages.event(
                conn,
                row,
                "rule_observed:" + version,
                "existing_gates_retained",
                policy_version=version,
                threshold_cents=threshold,
            )
