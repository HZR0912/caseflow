"""D8 authorized replay over original events and the current D7 business projection.

Tokens and explanations are disposable presentation artifacts, never workflow state.
Every read/action admission rechecks the owned conversation and original object.
"""

import json
from datetime import UTC, datetime, timedelta
from typing import Literal

from pydantic import Field

from core.assistant.contracts import ThinkingMode
from core.errors import ApprovalError
from core.graph.approval_service import digest
from core.graph.contracts import StrictModel


class ActionInput(StrictModel):
    token: str = Field(min_length=1, max_length=16000)


class ExplainInput(StrictModel):
    fact_version: str = Field(min_length=64, max_length=64)
    thinking_mode: ThinkingMode | None = Field(default=None, exclude_if=lambda v: v != "deep")


Kind = Literal["approval", "personnel"]


def progress(record, business, closed=False):
    if record.get("approval_view") and record["status"] not in {
        "cancelled",
        "expired",
        "rejected",
        "superseded",
        "completed",
    }:
        record = {**record, **record["approval_view"]}
    steps = (record.get("execution") or {}).get("steps", [])
    delivery = business.get("delivery") or {}
    if closed or record.get("manual_closure"):
        return "manually_closed", "人工结案，保留实际效果"
    if any(s.get("outcome_unknown") for s in steps):
        return "unknown", "结果未知，待原键核对"
    if (record.get("execution") or {}).get("status") in {"compensating", "compensation_waiting"}:
        return "compensating", "补偿处理中，结果待核对"
    if record["status"] in {"cancelled", "expired", "rejected", "superseded"}:
        return record["status"], "原流程已停止，保留已发生效果"
    if record.get("expired") and record["status"] not in {"succeeded", "completed"}:
        return "expired", "审批期限已到，等待原流程核对，保留已发生效果"
    if delivery.get("status") == "partially_delivered" or (
        record.get("procurement_result", {}).get("pending_verification_seats", 0) > 0
        and (delivery.get("delivered_seats") or 0) > 0
    ):
        return "partial", "部分完成，剩余范围待办理"
    if delivery.get("status") == "purchased_unassigned":
        return "unassigned", "已购未分配"
    if record["status"] in {"succeeded", "completed"}:
        return "succeeded", "业务成功，实际回执已核验"
    if (
        record["status"] in {"scheduled", "waiting_effective"}
        or record.get("waiting_reason") == "onboarding_effective_at_pending"
    ):
        return "waiting_effective", "等待生效"
    if record["status"] in {"running", "queued", "approved", "retry_waiting"}:
        return "running", "已批准，等待执行或正在执行"
    if record["status"] in {"blocked", "failed"}:
        return "blocked", "办理受阻，需核对"
    return "waiting_others", "等待他人确认或审批"


async def aftercare_summary(conn, tenant, rid):
    """Aggregate only aftercare linked to this authorized original request."""
    return await (
        await conn.execute(
            """
            WITH cases AS (
                SELECT * FROM procurement_seat_refund_cases
                WHERE tenant=%(tenant)s AND source_request_id=%(rid)s
            ), settled AS (
                SELECT DISTINCT c.id, c.seat_units, l.amount_cents
                FROM cases c
                JOIN approval_requests a ON a.tenant=c.tenant AND a.id=c.refund_request_id
                JOIN execution_runs e ON e.request_id=a.id
                CROSS JOIN LATERAL jsonb_array_elements(e.journal->'steps') j
                JOIN mockcorp_receipts r ON r.tenant=c.tenant AND r.key=j->>'key'
                JOIN mockcorp_ledger l ON l.tenant=r.tenant AND l.idempotency_key=r.key
                WHERE c.status='refunded' AND j->>'status'='succeeded'
                  AND j->>'operation'='money.refund' AND r.status_code=201
                  AND r.response->>'operation'='money.refund' AND r.response->>'dry_run'='false'
                  AND r.response->'result'->>'id'=j->'result'->>'id'
                  AND r.response->'result'->>'case_id'=c.id::text
                  AND r.response->'result'->>'order_id'=c.order_id
                  AND r.response->'result'->'seat_units'=to_jsonb(c.seat_units)
                  AND l.entry_type='refund' AND l.order_id=c.order_id AND l.amount_cents>0
                  AND r.response->'result'->'amount_cents'=to_jsonb(l.amount_cents)
                  AND c.seat_units=(SELECT sum(q.units) FROM procurement_seat_refund_claims q
                                    WHERE q.case_id=c.id AND q.state='refunded')
            )
            SELECT
                COALESCE((SELECT sum(seat_units) FROM settled),0)::bigint AS settled_refund_seats,
                COALESCE((SELECT sum(amount_cents) FROM settled),0)::bigint AS settled_refund_cents,
                (SELECT count(*) FROM cases c
                 JOIN procurement_manual_reviews m ON m.id=c.review_id AND m.tenant=c.tenant
                     AND m.request_id=c.source_request_id AND m.order_id=c.order_id
                 WHERE c.status='manual_review_required' AND m.status='manual_review_required')
                    AS pending_refund_reviews,
                (SELECT count(DISTINCT c.id) FROM procurement_seat_rebind_cases c
                 JOIN mockcorp_asset_effects e ON e.tenant=c.tenant
                     AND e.request_id=c.asset_request_id AND e.operation='money.rebind_seat'
                     AND e.resource_id='user_binding:'||c.seat_id
                 JOIN mockcorp_receipts r ON r.tenant=e.tenant AND r.key=e.receipt_key
                 WHERE c.tenant=%(tenant)s AND c.source_request_id=%(rid)s AND c.status='submitted'
                   AND r.status_code=200 AND r.response->>'operation'='money.rebind_seat'
                   AND r.response->>'dry_run'='false' AND r.response->'result'->>'id'=c.seat_id
                   AND r.response->'result'->>'version'=e.after_version) AS settled_rebinds
            """,
            {"tenant": tenant, "rid": rid},
        )
    ).fetchone()


class Followup:
    def __init__(self, conversations):
        self.c = conversations
        self.a = conversations.approvals

    async def authorize(self, subject, sid, kind, rid):
        current = self.a.current_subject(subject.id, subject.tenant)
        if not current or not current.active or current != subject:
            raise ApprovalError(403, "assistant_followup_identity_changed")
        await self.c.get(current, sid)
        async with self.a.connection() as conn:
            linked = await (
                await conn.execute(
                    "SELECT 1 FROM assistant_submissions WHERE session_id=%s "
                    "AND request_kind=%s AND request_id=%s",
                    (sid, kind, rid),
                )
            ).fetchone()
            scope = await self.c.scope(conn, current)
        if not linked:
            raise ApprovalError(404, "assistant_followup_submission_not_found")
        if kind == "approval":
            record = await self.a.get(rid, current)
        else:
            from core.access_lifecycle.personnel import get

            record = await get(self.a, current, rid)
        return record, scope

    async def facts(self, subject, sid, kind, rid):
        record, scope = await self.authorize(subject, sid, kind, rid)
        business = record.get("business") or (record.get("approval_view") or {}).get("business")
        if not business:
            business = dict(
                business_type=record.get("mode"),
                title="人员办理",
                status=record["status"],
                fields=[],
                progress=dict(next_action="进入原人员流程核对"),
                relations=record.get("corrections", []),
            )
        async with self.a.connection() as conn:
            resolution = (
                await (
                    await conn.execute(
                        "SELECT decision FROM reconciliation_resolutions WHERE request_id=%s",
                        (rid,),
                    )
                ).fetchone()
                if kind == "approval"
                else None
            )
            aftercare = (
                await aftercare_summary(conn, subject.tenant, rid)
                if kind == "approval" and business.get("business_type") == "procurement"
                else None
            )
        if kind == "approval":
            from core.procurement.manual_closure import load_manual_closure

            async with self.a.connection() as conn:
                closure = await load_manual_closure(conn, subject.tenant, rid)
        else:
            closure = None
        state, label = progress(record, business, bool(resolution or closure))
        execution_record = record.get("approval_view") or record
        # No raw error text, private turns, execution arguments or internal policy snapshots.
        facts = dict(
            request_ref=dict(kind=kind, id=rid),
            business=business,
            status=record["status"],
            plan_version=execution_record.get("plan_hash") or str(record.get("version")),
            current_gate=execution_record.get("current_gate"),
            expires_at=str(record.get("expires_at")) if record.get("expires_at") else None,
            progress=dict(state=state, label=label),
            effects=[
                {k: s.get(k) for k in ("step_id", "operation", "status", "key", "outcome_unknown")}
                for s in (execution_record.get("execution") or {}).get("steps", [])
            ],
            corrections=[
                {k: c.get(k) for k in ("id", "source_id", "result_id", "source_version")}
                for c in record.get("corrections", [])
            ],
            remaining=None if closure else record.get("revision_scope"),
        )
        if aftercare is not None:
            facts["aftercare_summary"] = aftercare
        actions = [dict(id="open_request", label="进入原办理流程核对", requires_confirmation=False)]
        if state == "unknown":
            actions = [dict(id="reconcile", label="进入原键核对", requires_confirmation=False)]
        elif state in {"partial", "unassigned", "blocked", "cancelled", "expired"}:
            actions.append(
                dict(
                    id="review_remaining",
                    label="核对保留效果与原补正流程",
                    requires_confirmation=True,
                )
            )
        # The action is admission to the original UI, never a new write dispatcher.
        # Original eligibility, confirmation, gates and idempotency are rechecked there.
        facts["allowed_actions"] = actions
        facts = json.loads(json.dumps(facts, default=str))
        return facts, digest(facts), scope

    def token(self, subject, sid, data):
        return self.c.seal(subject, sid, data)

    def decode(self, subject, sid, token, purpose, scope, kind, rid):
        try:
            value = self.c.open(subject, sid, token)
            if (
                value["purpose"] != purpose
                or value["scope"] != scope
                or value["kind"] != kind
                or value["rid"] != rid
                or datetime.fromisoformat(value["expires"]) <= datetime.now(UTC)
            ):
                raise ValueError("binding")
            return value
        except (ApprovalError, ValueError, TypeError, KeyError) as exc:
            raise ApprovalError(409, "assistant_followup_resync_required") from exc

    async def read(self, subject, sid, kind, rid, cursor=None, limit=100):
        _facts, _version, scope = await self.facts(subject, sid, kind, rid)
        table = "workflow_events" if kind == "approval" else "personnel_events"
        after, anchor = 0, None
        if cursor:
            saved = self.decode(subject, sid, cursor, "followup_cursor_v1", scope, kind, rid)
            after, anchor = saved["after"], saved["anchor"]
        async with self.a.connection() as conn:
            if after:
                row = await (
                    await conn.execute(
                        f"SELECT event_key FROM {table} WHERE request_id=%s AND id=%s", (rid, after)
                    )
                ).fetchone()
                if not row or digest(row["event_key"]) != anchor:
                    raise ApprovalError(409, "assistant_followup_resync_required")
            rows = await (
                await conn.execute(
                    f"SELECT id,event_key,status,created_at FROM {table} "
                    "WHERE request_id=%s AND id>%s ORDER BY id LIMIT %s",
                    (rid, after, limit + 1),
                )
            ).fetchall()
        selected = rows[:limit]
        if selected:
            after, anchor = selected[-1]["id"], digest(selected[-1]["event_key"])
        # Fence changes during the event read. The next read always loads current facts.
        latest, latest_version, latest_scope = await self.facts(subject, sid, kind, rid)
        if latest_scope != scope:
            raise ApprovalError(403, "assistant_followup_scope_changed")
        expires = (datetime.now(UTC) + timedelta(hours=24)).isoformat()
        return dict(
            schema_version=1,
            facts=latest,
            fact_version=latest_version,
            events=[
                dict(
                    id=f"{kind}:{rid}:{r['id']}",
                    sequence=r["id"],
                    status=r["status"],
                    occurred_at=r["created_at"].isoformat(),
                )
                for r in selected
            ],
            cursor=self.token(
                subject,
                sid,
                dict(
                    purpose="followup_cursor_v1",
                    kind=kind,
                    rid=rid,
                    scope=scope,
                    after=after,
                    anchor=anchor,
                    expires=expires,
                ),
            ),
            has_more=len(rows) > limit,
            actions=[
                {
                    **action,
                    "token": self.token(
                        subject,
                        sid,
                        dict(
                            purpose="followup_action_v1",
                            kind=kind,
                            rid=rid,
                            scope=scope,
                            action=action["id"],
                            fact_version=latest_version,
                            expires=(datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
                        ),
                    ),
                }
                for action in latest["allowed_actions"]
            ],
        )

    async def action(self, subject, sid, kind, rid, action, token):
        facts, version, scope = await self.facts(subject, sid, kind, rid)
        saved = self.decode(subject, sid, token, "followup_action_v1", scope, kind, rid)
        if (
            saved["fact_version"] != version
            or saved["action"] != action
            or action not in {a["id"] for a in facts["allowed_actions"]}
        ):
            raise ApprovalError(409, "assistant_followup_action_stale")
        return dict(
            href=f"#/workspace/{'requests' if kind == 'approval' else 'personnel'}/{rid}",
            original_flow_required=True,
            fact_version=version,
        )
