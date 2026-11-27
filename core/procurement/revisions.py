"""Read-only receipt evidence retained by the existing atomic revision command."""

from core.errors import ApprovalError
from core.procurement.receipt_evidence import CHANGED, INVALID, AllocationEvidence, inspect_effects
from core.tools.preview_auth import digest


def approval_amount(context):
    return max(
        context.get("approval_total_cents") or 0,
        context["total_cents"] + (context.get("source_revision") or {}).get("paid_cents", 0),
    )


def payment_proof(parent, evidence):
    return digest(
        {
            "parent": parent["id"],
            "plan": parent["plan_hash"],
            "orders": evidence["orders"],
        }
    )


async def inspect_retained(
    conn,
    service,
    parent,
    *,
    allocation=False,
    require_complete=False,
    evidence: AllocationEvidence | None = None,
):
    chain = [parent]
    visited = {parent["id"]}
    while source := chain[-1]["snapshot"]["procurement"].get("source_revision"):
        row = await source_row(conn, chain[-1], source, visited)
        chain.append(row)
        visited.add(row["id"])
    proof, first_issue = None, None
    for row in reversed(chain):
        proof, reason = await inspect_effects(
            conn,
            service,
            row,
            proof,
            allocation=allocation,
            collect_pending=row["id"] == parent["id"],
            evidence=(
                evidence
                if row["id"] == parent["id"] or evidence is None
                else AllocationEvidence(anomalies=evidence.anomalies)
            ),
        )
        if reason and require_complete:
            raise ApprovalError(409, reason)
        first_issue = first_issue or reason
    return proof, first_issue


async def retained(conn, service, parent, *, allocation=False):
    proof, _ = await inspect_retained(
        conn,
        service,
        parent,
        allocation=allocation,
        require_complete=True,
    )
    return proof


async def source_row(conn, row, proof, visited):
    if proof["parent_id"] in visited:
        raise ApprovalError(409, INVALID)
    parent = await (
        await conn.execute(
            "SELECT * FROM approval_requests WHERE tenant=%s AND id=%s",
            (row["tenant"], proof["parent_id"]),
        )
    ).fetchone()
    if (
        not parent
        or parent["requester"] != row["requester"]
        or parent["plan_hash"] != proof["parent_plan_hash"]
    ):
        raise ApprovalError(409, INVALID)
    return parent


async def verify(conn, service, row):
    proof = row["snapshot"]["procurement"].get("source_revision")
    if not proof:
        return None
    parent = await source_row(conn, row, proof, {row["id"]})
    actual = await retained(
        conn,
        service,
        parent,
        allocation=bool(row["snapshot"]["procurement"].get("allocation_order_id")),
    )
    if proof != actual:
        raise ApprovalError(409, CHANGED)
    return actual
