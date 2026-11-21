"""Receipt-bound remaining onboarding, without copying a prior execution journal."""

from core.errors import ApprovalError
from core.graph.contracts import Plan, Ref
from core.tools.preview_auth import digest


async def source(conn, cipher, subject, correction_id, *, result_id=None, depth=0):
    from apps.mockcorp.preview import SCHEMAS

    from core.tools.execution import idempotency_key

    if depth > 10:
        raise ApprovalError(409, "onboarding_continuation_chain_invalid")
    correction = await (
        await conn.execute(
            "SELECT * FROM workspace_corrections WHERE tenant=%s AND id=%s",
            (subject.tenant, correction_id),
        )
    ).fetchone()
    if not correction or correction["requester"] != subject.id:
        raise ApprovalError(403, "correction_requester_required")
    if correction["source_kind"] != "approval" or correction["business_type"] != "onboarding":
        raise ApprovalError(409, "correction_business_mismatch")
    if correction["result_id"] and correction["result_id"] != result_id:
        raise ApprovalError(409, "correction_already_submitted")
    row = await (
        await conn.execute(
            "SELECT * FROM approval_requests WHERE tenant=%s AND id=%s",
            (subject.tenant, correction["source_id"]),
        )
    ).fetchone()
    if (
        not row
        or row["requester"] != subject.id
        or row["plan_hash"] != correction["source_version"]
        or digest(row["snapshot"]) != row["plan_hash"]
        or row["status"] not in {"cancelled", "blocked", "expired", "rejected"}
        or not row["snapshot"].get("onboarding_p5")
    ):
        raise ApprovalError(409, "onboarding_continuation_source_invalid")
    plan = cipher.open(row["execution_payload"], subject.tenant, row["id"])
    if digest(plan.model_dump(mode="json", exclude_unset=True)) != row["snapshot"].get(
        "execution_plan_hash"
    ):
        raise ApprovalError(409, "onboarding_continuation_plan_changed")
    saved = await (
        await conn.execute("SELECT journal FROM execution_runs WHERE request_id=%s", (row["id"],))
    ).fetchone()
    entries = {s["step_id"]: s for s in (saved or {}).get("journal", {}).get("steps", [])}
    outputs, receipts = {}, {}
    inherited = row["snapshot"]["onboarding_p5"].get("continuation")
    ancestor = None
    if inherited:
        ancestor = await source(
            conn,
            cipher,
            subject,
            inherited["correction_id"],
            result_id=row["id"],
            depth=depth + 1,
        )
        if ancestor["proof"] != inherited:
            raise ApprovalError(409, "onboarding_continuation_evidence_changed")
        outputs.update(ancestor["outputs"])
        receipts.update(ancestor["receipts"])
        if set(outputs) & {s.id for s in plan.steps}:
            raise ApprovalError(409, "onboarding_retained_effect_repeated")
    for step in plan.ordered_steps():
        entry = entries.get(step.id, {})
        if entry.get("status", "pending") in {"pending", "not_started", "skipped"}:
            if entry.get("attempts") or entry.get("key"):
                raise ApprovalError(409, "onboarding_original_receipt_reconciliation_required")
            continue
        if entry.get("outcome_unknown") or entry.get("status") in {"running", "partial_success"}:
            raise ApprovalError(409, "onboarding_original_receipt_reconciliation_required")
        if any(isinstance(v, Ref) and v.step not in outputs for v in step.arguments.values()):
            raise ApprovalError(409, "onboarding_original_receipt_reconciliation_required")
        args = (
            SCHEMAS[step.operation]
            .model_validate(
                {
                    k: outputs[v.step][v.field] if isinstance(v, Ref) else v
                    for k, v in step.arguments.items()
                }
            )
            .model_dump(mode="json")
        )
        key = idempotency_key(row["tenant"], row["id"], row["plan_hash"], step, args)
        receipt = await (
            await conn.execute(
                "SELECT fingerprint,status_code,response,created_at FROM mockcorp_receipts "
                "WHERE tenant=%s AND key=%s",
                (subject.tenant, key),
            )
        ).fetchone()
        if entry.get("status") != "succeeded":
            rejected = await (
                await conn.execute(
                    "SELECT 1 FROM mockcorp_oplog WHERE tenant=%s AND idempotency_key=%s "
                    "AND operation=%s AND NOT dry_run AND outcome='rejected' "
                    "AND status_code BETWEEN 400 AND 499 AND error_code=%s LIMIT 1",
                    (subject.tenant, key, step.operation, entry.get("code")),
                )
            ).fetchone()
            if entry.get("key") == key and not receipt and rejected:
                continue
            raise ApprovalError(409, "onboarding_original_receipt_reconciliation_required")
        if (
            entry.get("key") != key
            or not receipt
            or receipt["status_code"] != 201
            or receipt["fingerprint"] != digest({"operation": step.operation, "payload": args})
            or receipt["response"].get("operation") != step.operation
            or receipt["response"].get("dry_run") is not False
            or not receipt["response"].get("result", {}).get("id")
            or {"id": receipt["response"].get("result", {}).get("id")} != entry.get("result")
        ):
            raise ApprovalError(409, "onboarding_receipt_binding_invalid")
        outputs[step.id] = entry["result"]
        receipts[step.id] = receipt
    if ancestor:
        entries = {**ancestor["entries"], **entries}
        old_steps = {s.id: s for s in ancestor["plan"].steps}
        old_steps.update({s.id: s for s in plan.steps})
        plan = Plan.model_validate({**plan.model_dump(), "steps": list(old_steps.values())})
    users = {}
    for index, person in enumerate(row["snapshot"]["onboarding_p5"]["hr_records"], 1):
        entry = outputs.get(f"p{index}_user")
        if not entry:
            continue
        actual = await (
            await conn.execute(
                "SELECT state->'users'->%s AS value FROM mockcorp_state WHERE tenant=%s",
                (entry["id"], subject.tenant),
            )
        ).fetchone()
        links = await (
            await conn.execute(
                "SELECT person_id,status FROM asset_account_links WHERE tenant=%s "
                "AND system='identity' AND external_id=%s",
                (subject.tenant, entry["id"]),
            )
        ).fetchall()
        if (
            not actual
            or not actual["value"]
            or not actual["value"].get("active")
            or actual["value"].get("username") != person["username"]
            or not links
            or any(
                i["person_id"] != person["person_id"] or i["status"] != "confirmed" for i in links
            )
        ):
            raise ApprovalError(409, "onboarding_continuation_identity_changed")
        users[person["person_id"]] = entry["id"]
    mailboxes = []
    for step in plan.steps:
        if step.operation != "identity.create_mailbox" or step.id not in outputs:
            continue
        identifier = outputs[step.id]["id"]
        current = await (
            await conn.execute(
                "SELECT state->'mailboxes'->%s AS value FROM mockcorp_state WHERE tenant=%s",
                (identifier, subject.tenant),
            )
        ).fetchone()
        if (
            not current
            or not current["value"]
            or not current["value"].get("active")
            or (
                current["value"].get("user_id") not in users.values()
                or current["value"].get("email") != step.arguments["email"]
            )
        ):
            raise ApprovalError(409, "onboarding_continuation_mailbox_changed")
        mailboxes.append(identifier)
    for step in plan.steps:
        collection = {"code.invite_member": "members", "ticket.create_ticket": "tickets"}.get(
            step.operation
        )
        if not collection or step.id not in outputs:
            continue
        expected = receipts[step.id]["response"]["result"]
        current = await (
            await conn.execute(
                "SELECT state->%s->%s AS value FROM mockcorp_state WHERE tenant=%s",
                (collection, outputs[step.id]["id"], subject.tenant),
            )
        ).fetchone()
        fields = (
            ("repo_id", "user_id", "permission")
            if collection == "members"
            else ("project_id", "assignee_id", "title")
        )
        if (
            not current
            or not current["value"]
            or any(current["value"].get(field) != expected.get(field) for field in fields)
        ):
            raise ApprovalError(409, "onboarding_continuation_resource_changed")
    proof = {
        "correction_id": correction_id,
        "source_id": row["id"],
        "source_plan_hash": row["plan_hash"],
        "retained": [
            {"step_id": sid, "receipt_key": entries[sid]["key"]} for sid in sorted(outputs)
        ],
        "users": users,
        "mailboxes": sorted(mailboxes),
    }
    if inherited:
        proof["ancestor"] = inherited
    if row["snapshot"].get("procurement"):
        from types import SimpleNamespace

        from core.procurement.revisions import retained

        proof["procurement"] = await retained(conn, SimpleNamespace(cipher=cipher), row)
    return dict(
        row=row, plan=plan, outputs=outputs, entries=entries, receipts=receipts, proof=proof
    )


def remaining(plan, original):
    """Only remove exact prior actions; do not replace an already completed intent."""
    if not original:
        return plan
    old = {s.id: s for s in original["plan"].steps}
    outputs = original["outputs"]
    steps = []
    for step in plan.steps:
        if step.id in outputs:

            def resolved(arguments):
                return {
                    k: outputs[v.step][v.field] if isinstance(v, Ref) and v.step in outputs else v
                    for k, v in arguments.items()
                }

            if step.operation != old[step.id].operation or resolved(step.arguments) != resolved(
                old[step.id].arguments
            ):
                raise ApprovalError(409, "onboarding_retained_effect_input_changed")
            continue
        args = {
            k: outputs[v.step][v.field] if isinstance(v, Ref) and v.step in outputs else v
            for k, v in step.arguments.items()
        }
        steps.append(
            step.model_copy(
                update={
                    "arguments": args,
                    "depends_on": [d for d in step.depends_on if d not in outputs],
                }
            )
        )
    if not steps:
        raise ApprovalError(409, "onboarding_no_remaining_actions")
    return Plan.model_validate({**plan.model_dump(), "steps": steps})


async def prepare_plan(
    service, subject, plan, context, *, request=None, settings=None, metadata=None
):
    proof = (context or {}).get("continuation")
    if not proof:
        return plan
    async with service.connection() as conn:
        original = await source(conn, service.cipher, subject, proof["correction_id"])
    if original["proof"] != proof:
        raise ApprovalError(409, "onboarding_continuation_evidence_changed")
    if original["row"]["snapshot"].get("procurement"):
        from core.procurement.onboarding import remaining_purchase

        if request is None or not request.procurement:
            raise ApprovalError(409, "onboarding_original_procurement_required")
        procurement, combined = await remaining_purchase(
            service, settings, subject, request, context, plan, original
        )
        if metadata is not None:
            metadata["procurement"] = procurement.model_dump(mode="json")
        return remaining(combined, original)
    return remaining(plan, original)
