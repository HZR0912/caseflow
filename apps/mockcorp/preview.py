"""依赖感知的批量预演：同一私有事务状态内推进，最终不提交业务或幂等收据。"""

from __future__ import annotations

from core.assets.operations import ASSET_SCHEMAS
from core.graph.contracts import Plan, Ref
from pydantic import ValidationError

from apps.mockcorp.domain import BusinessError, apply
from apps.mockcorp.models import (
    AssignTickets,
    BindSeat,
    CreateMailbox,
    CreateOrder,
    CreateTicket,
    CreateUser,
    Identifier,
    InviteMember,
    Refund,
)
from apps.mockcorp.store import LogEntry, Outcome, Reply, Store


class InviteInRepo(InviteMember):
    repo_id: Identifier


SCHEMAS = {
    **ASSET_SCHEMAS,
    "identity.create_user": CreateUser,
    "identity.create_mailbox": CreateMailbox,
    "code.invite_member": InviteInRepo,
    "ticket.create_ticket": CreateTicket,
    "money.create_order": CreateOrder,
    "money.bind_seat": BindSeat,
    "money.refund": Refund,
    "ticket.assign_tickets": AssignTickets,
}


def preview_plan(store: Store, tenant: str, actor: str, plan: Plan) -> Reply:
    def handle(state: dict, receipt: dict | None) -> Outcome:
        return Outcome(
            Reply(200, simulate(state, plan)),
            persist=False,
            log=LogEntry(dry_run=True),
        )

    return store.transact(tenant, None, handle, operation="plan.preview", actor=actor)


def simulate(
    state, plan, *, restricted=False, financial_feedback=True, quote_secret="", quote_tenant=""
):
    results: dict[str, dict] = {}
    statuses = {}
    items = []
    for step in plan.ordered_steps():
        if any(dep not in results for dep in step.depends_on):
            statuses[step.id] = "skipped"
            items.append({"step_id": step.id, "status": "skipped", "code": "dependency_failed"})
            continue
        try:
            args = {
                key: results[value.step][value.field] if isinstance(value, Ref) else value
                for key, value in step.arguments.items()
            }
            payload = SCHEMAS[step.operation].model_validate(args).model_dump(mode="json")
            status = "ok"
            if restricted and step.operation.startswith(("identity.", "code.")):
                status = "pending_resource_review"
            if restricted and step.operation.startswith("money.") and not financial_feedback:
                # No domain money operation or ledger access, including failures.
                result, diff = {"id": "preview_" + step.id}, []
                status = "pending_financial_review"
            else:
                result, diff, _ = apply(
                    state,
                    step.operation,
                    payload,
                    quote_secret=quote_secret,
                    tenant=quote_tenant,
                )
            if restricted:
                pending = {statuses[dep] for dep in step.depends_on}
                if "pending_financial_review" in pending:
                    status = "pending_financial_review"
                elif status == "ok" and "pending_resource_review" in pending:
                    status = "pending_resource_review"
            statuses[step.id] = status
            results[step.id] = result
            items.append({"step_id": step.id, "status": status, "result": result, "diff": diff})
        except (BusinessError, ValidationError) as exc:
            statuses[step.id] = "conflict"
            code = exc.code if isinstance(exc, BusinessError) else "invalid_tool_arguments"
            items.append({"step_id": step.id, "status": "conflict", "code": code})
    body = {"dry_run": True, "ok": all(s == "ok" for s in statuses.values()), "steps": items}
    if restricted:
        body["ready_for_approval"] = all(
            s in {"ok", "pending_resource_review", "pending_financial_review"}
            for s in statuses.values()
        )
    return body
