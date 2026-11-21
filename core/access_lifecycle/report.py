"""Per-asset evidence and actual provider state, including unpaid subscription residuals."""

from copy import deepcopy

from core.assets.scope import checked_scope
from core.errors import ApprovalError


async def report(service, subject, request_id):
    async with service.connection() as conn:
        row = await service.row(conn, request_id, subject)
        await service.readable(row, subject, conn=conn)
        doc = row["snapshot"].get("lifecycle")
        if not doc:
            raise ApprovalError(404, "lifecycle_request_not_found")
        scope = await checked_scope(conn, service.policy, subject, doc["subject_id"])
        if any(not scope.systems[d["system"]].allowed for d in doc["dispositions"]):
            raise ApprovalError(403, "asset_effect_read_forbidden")
        if (
            any(d["system"] == "money" for d in doc["dispositions"])
            and not scope.financial_feedback
        ):
            raise ApprovalError(403, "asset_effect_read_forbidden")
        effects = await (
            await conn.execute(
                "SELECT e.*,r.status_code,r.response FROM mockcorp_asset_effects e "
                "JOIN mockcorp_receipts r ON r.tenant=e.tenant AND r.key=e.receipt_key "
                "WHERE e.tenant=%s AND e.request_id=ANY(%s) ORDER BY e.created_at",
                (subject.tenant, [request_id, *doc.get("prior_requests", [])]),
            )
        ).fetchall()
        run = await (
            await conn.execute(
                "SELECT journal FROM execution_runs WHERE request_id=%s", (request_id,)
            )
        ).fetchone()
        isolation = await (
            await conn.execute(
                "SELECT request_id,version,active FROM access_lifecycle_fences "
                "WHERE tenant=%s AND subject_id=%s",
                (subject.tenant, doc["subject_id"]),
            )
        ).fetchone()
        state = (
            await (
                await conn.execute(
                    "SELECT state FROM mockcorp_state WHERE tenant=%s", (subject.tenant,)
                )
            ).fetchone()
        )["state"]
        items = deepcopy(doc["dispositions"])
        for d in items:
            kind, _, rid = d["resource_id"].partition(":")
            matching = [
                e
                for e in effects
                if e["system"] == d["system"]
                and (
                    e["resource_id"] == d["resource_id"]
                    or (
                        kind == "mailbox"
                        and any(
                            c["collection"] == "mailboxes" and c["id"] == rid for c in e["changes"]
                        )
                    )
                )
            ]
            d["receipts"] = [
                dict(
                    key=e["receipt_key"],
                    request_id=e["request_id"],
                    changes=e["changes"],
                    after_version=e["after_version"],
                    confirmed=200 <= e["status_code"] < 300
                    and e["response"].get("diff") == e["changes"],
                )
                for e in matching
            ]
            d["execution_status"] = (
                "confirmed"
                if d["receipts"] and all(r["confirmed"] for r in d["receipts"])
                else "not_executed"
            )
            collection = {
                "membership": "members",
                "ticket": "tickets",
                "user_binding": "seats",
                "license": "orders",
                "mailbox": "mailboxes",
                "account": "users",
            }.get(kind)
            if collection:
                d["actual"] = {"resource": state[collection].get(rid)}
            # Historical receipts do not authorize reading a resource that moved departments.
            parent = (
                (state["members"].get(rid) or {}).get("repo_id")
                if kind == "membership"
                else (
                    (state["tickets"].get(rid) or {}).get("project_id")
                    if kind == "ticket"
                    else (
                        (state["seats"].get(rid) or {}).get("order_id")
                        if kind == "user_binding"
                        else rid
                        if kind in {"repository", "license", "project"}
                        else None
                    )
                )
            )
            if parent and parent not in scope.systems[d["system"]].resource_ids:
                d["actual"] = {"status": "outside_current_scope"}
                continue
            if kind == "account":
                account = await (
                    await conn.execute(
                        "SELECT identity_user_id,data,version FROM mockcorp_accounts "
                        "WHERE tenant=%s "
                        "AND system=%s AND external_id=%s",
                        (subject.tenant, d["system"], rid),
                    )
                ).fetchone()
                d["actual"] = dict(account) if account else {"resource": None}
                if account:
                    d["actual"]["resource"] = state["users"].get(account["identity_user_id"])
            if kind == "repository":
                meta = await (
                    await conn.execute(
                        "SELECT data,version FROM mockcorp_asset_metadata "
                        "WHERE tenant=%s AND system='code' AND resource_id=%s",
                        (subject.tenant, rid),
                    )
                ).fetchone()
                d["actual"] = dict(meta) if meta else {"resource": None}
            if kind in {"license", "user_binding"}:
                seat = state["seats"].get(rid) if kind == "user_binding" else None
                order = state["orders"].get(seat["order_id"] if seat else rid)
                if order:
                    metadata = await (
                        await conn.execute(
                            "SELECT data,version FROM mockcorp_asset_metadata "
                            "WHERE tenant=%s AND system='money' AND resource_id=%s",
                            (subject.tenant, order["id"]),
                        )
                    ).fetchone()
                    d["actual"]["subscription"] = (
                        dict(metadata) if metadata else {"status": "unknown"}
                    )
                    occupied = sum(
                        s["active"] and s["order_id"] == order["id"]
                        for s in state["seats"].values()
                    )
                    d["actual"].update(
                        available_pool=max(0, order["quantity"] - occupied),
                        purchased_cents=order["total_cents"],
                        refunded_cents=order["refunded_cents"],
                        unbinding_is_refund=False,
                        subscription_action="pending_separate_disposal",
                    )
                    if seat:
                        d["actual"]["binding_released"] = not seat["active"]
                        d["actual"]["release_confirmed_by_receipt"] = any(
                            c["collection"] == "seats"
                            and c["id"] == seat["id"]
                            and c["after"]
                            and not c["after"]["active"]
                            for receipt in d["receipts"]
                            if receipt["confirmed"]
                            for c in receipt["changes"]
                        )
            if d["destination"] == "retain":
                d["execution_status"] = "retained"
            if d["destination"] == "pending_disposal":
                d["execution_status"] = "pending_disposal"
        return {
            "request_id": request_id,
            "status": row["status"],
            "mode": doc["mode"],
            "case_id": doc["case_id"],
            "version": doc["version"],
            "snapshot_id": doc["snapshot_id"],
            "effective_at": doc["effective_at"],
            "isolation": dict(isolation) if isolation else None,
            "failure_policy": doc["failure_policy"],
            "items": items,
            "journal": run["journal"] if run else None,
            "capability_boundary": doc["capability_boundary"],
        }
