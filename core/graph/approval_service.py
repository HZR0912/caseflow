"""Persisted approval lifecycle. DB intent precedes resumable checkpoint advancement."""

from __future__ import annotations

import asyncio
import hashlib
import json
from contextlib import asynccontextmanager
from copy import copy
from datetime import UTC, datetime, timedelta
from uuid import NAMESPACE_URL, uuid5

import psycopg
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.types import Command
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from core.errors import ApprovalError
from core.graph.approval import ApprovalDecision, build_approval_graph
from core.graph.workflow import Redactor
from core.memory.organization import (
    ensure_active_member,
    has_qualified_leader,
    is_mentor_only_for,
    managed_departments_for,
    resolve_request_department,
    subordinate_ids_for,
)
from core.policy.opa_client import PolicyContext, PolicyQuery, PolicyResource, PolicySubject
from core.procurement.routing import can_confirm_purchase, uses_manager_routing
from core.tools.payload import PreparedApproval

__all__ = ["ApprovalError", "ApprovalService", "digest"]


def digest(value):
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


class ApprovalService:
    def __init__(
        self,
        url,
        policy,
        ttl_hours=24,
        cipher=None,
        *,
        pool=None,
        approvers_provider=None,
        settings_provider=None,
    ):
        self.url = url.replace("postgresql+psycopg://", "postgresql://")
        self.policy = policy
        self.ttl_hours = ttl_hours
        self.cipher = cipher
        self.ready = False
        self.setup_lock = asyncio.Lock()
        self.pool = pool
        self._audit = None
        # 可信审批人候选（来自服务端凭证）。用于“待指派”判断：
        # 只有真的有人具备所需能力与额度时，才不进入 pending_assignment。
        self.approvers_provider = approvers_provider
        # Set by the API/worker wiring after construction; procurement runtime
        # checks need the supplier URL, the worker client and the service identity.
        self.settings_provider = settings_provider
        self.background_jobs = None

    def approver_candidates(self) -> list[dict]:
        if self.approvers_provider is None:
            return []
        try:
            return list(self.approvers_provider() or [])
        except Exception:
            return []

    def current_subject(self, actor, tenant):
        for item in self.approver_candidates():
            if item.get("id") == actor and item.get("tenant") == tenant:
                fields = {k: v for k, v in item.items() if k in PolicySubject.model_fields}
                fields.setdefault("role", next(iter(item.get("roles") or []), "unknown"))
                return PolicySubject.model_validate(fields)
        return None

    @property
    def audit(self):
        # 延迟构造：core.audit 反向引用本模块的 ApprovalError，模块顶层互相 import 会成环。
        if self._audit is None:
            from core.audit.chain import AuditChain

            self._audit = AuditChain(self)
        return self._audit

    @asynccontextmanager
    async def connection(self):
        if getattr(self, "_caller_connection", None) is not None:
            yield self._caller_connection
            return
        if self.pool is not None:
            async with self.pool.connection() as conn:
                yield conn
        else:
            # Short-lived scripts and explicit restart probes own a fresh connection.
            async with await psycopg.AsyncConnection.connect(
                self.url,
                autocommit=True,
                row_factory=dict_row,
                prepare_threshold=0,
                connect_timeout=5,
            ) as conn:
                yield conn

    @asynccontextmanager
    async def session(self, lock_id=None, *, wait_for_lock=False):
        if getattr(self, "_caller_connection", None) is not None:
            async with self.locked_session(
                self._caller_connection, lock_id, wait_for_lock=wait_for_lock
            ) as session:
                yield session
            return
        try:
            async with self.connection() as conn:
                try:
                    async with self.locked_session(
                        conn, lock_id, wait_for_lock=wait_for_lock
                    ) as session:
                        yield session
                finally:
                    # Advisory locks belong to the physical connection, not the transaction.
                    # Release on success, rejection, error and cancellation BEFORE returning
                    # it to the pool. Discard a connection if cleanup cannot be confirmed.
                    if not conn.closed:
                        try:
                            await conn.execute("SELECT pg_advisory_unlock_all()")
                        except BaseException:
                            await conn.close()
                            raise
        except psycopg.Error as exc:
            raise ApprovalError(503, "approval_storage_unavailable") from exc

    @asynccontextmanager
    async def locked_session(self, conn, lock_id, *, wait_for_lock=False):
        saver = AsyncPostgresSaver(conn)
        if not self.ready:
            async with self.setup_lock:
                if not self.ready:
                    # Separate workers can initialize concurrently; serialize saver migrations.
                    # A blocking SELECT holds a snapshot while waiting. Concurrent
                    # checkpoint index creation waits for that snapshot, deadlocking
                    # the initializer against the lock waiter. Poll without a live
                    # statement/transaction instead.
                    for _ in range(600):
                        cursor = await conn.execute(
                            "SELECT pg_try_advisory_lock(60424001) AS locked"
                        )
                        if (await cursor.fetchone())["locked"]:
                            break
                        await asyncio.sleep(0.05)
                    else:
                        raise ApprovalError(503, "approval_setup_busy")
                    try:
                        await saver.setup()
                        self.ready = True
                    finally:
                        await conn.execute("SELECT pg_advisory_unlock(60424001)")
        if lock_id:
            key = int.from_bytes(hashlib.sha256(lock_id.encode()).digest()[:8], signed=True)
            acquired = False
            attempts = 600 if wait_for_lock else 1
            for attempt in range(attempts):
                cursor = await conn.execute("SELECT pg_try_advisory_lock(%s) AS locked", (key,))
                if (await cursor.fetchone())["locked"]:
                    acquired = True
                    break
                if wait_for_lock and attempt + 1 < attempts:
                    await asyncio.sleep(0.05)
            if not acquired:
                raise ApprovalError(409, "approval_busy_retry")
        yield conn, build_approval_graph(saver)

    def on_connection(self, conn):
        """Internal unit-of-work view; no second connection or executor.

        Caller initializes session(), owns the outer transaction and all locks.
        Approval checkpoints advance only after this transaction commits.
        """
        if not self.ready or conn.info.transaction_status != psycopg.pq.TransactionStatus.INTRANS:
            raise RuntimeError("caller_transaction_required")
        bound = copy(self)
        bound._caller_connection = conn
        return bound

    async def permitted(self, subject, action, request_id=None, *, context=None):
        if not getattr(subject, "active", True):
            return False
        decision = await self.policy.authorize(
            PolicyQuery(
                subject=subject,
                action=action,
                resource=PolicyResource(type="approval_request", id=request_id),
                context=context,
            )
        )
        return decision.allow

    async def require(self, subject, action, request_id=None, *, context=None):
        if not getattr(subject, "active", True):
            raise ApprovalError(403, "subject_inactive")
        decision = await self.policy.authorize(
            PolicyQuery(
                subject=subject,
                action=action,
                resource=PolicyResource(type="approval_request", id=request_id),
                context=context,
            )
        )
        if not decision.allow:
            if decision.reason in {
                "subject_inactive",
                "self_approval_forbidden",
                "duplicate_approver_forbidden",
                "mentor_not_approver",
                "hr_cannot_approve_finance",
                "security_admin_cannot_approve_procurement",
                "out_of_department_scope",
                "high_amount_capability_required",
                "approval_limit_exceeded",
                "approver_unassigned",
            }:
                raise ApprovalError(403, decision.reason)
            raise ApprovalError(403, "approval_policy_denied")

    async def row(self, conn, request_id, subject):
        cursor = await conn.execute(
            "SELECT * FROM approval_requests WHERE id=%s AND tenant=%s",
            (request_id, subject.tenant),
        )
        row = await cursor.fetchone()
        if row is None:
            raise ApprovalError(404, "approval_not_found")
        return row

    @staticmethod
    def _business_metadata(snapshot: dict) -> tuple[str, int, str]:
        """从冻结计划推导业务类型、总金额与风险等级。

        关键点（F3）：有 `employees` 不代表计划没有财务风险。是否涉及资金动作
        由计划里的 `money.*` 步骤决定，金额取计划实际的应付总额（含数量），
        不能用顶层“这是入职”覆盖掉内嵌席位采购。
        """
        procurement = snapshot.get("procurement")
        if procurement:
            from core.procurement.revisions import approval_amount

            # P7: the total was frozen at submit time together with its rule version.
            # Recomputing it here would let a later edit change the routed branch.
            return (
                "procurement",
                approval_amount(procurement),
                "high" if procurement.get("high_amount") else "medium",
            )
        facts = snapshot.get("facts") or {}
        steps = (snapshot.get("plan") or {}).get("steps") or []
        money_steps = [s for s in steps if str(s.get("operation", "")).startswith("money.")]
        total_cents = 0
        for step in money_steps:
            args = step.get("arguments") or {}
            if step.get("operation") != "money.create_order":
                continue
            unit, quantity = args.get("unit_price_cents"), args.get("quantity", 1)
            if type(unit) is not int or type(quantity) is not int or unit <= 0 or quantity <= 0:
                raise ApprovalError(409, "financial_plan_amount_invalid")
            if args.get("currency", "CNY") != "CNY":
                raise ApprovalError(409, "financial_plan_currency_unsupported")
            total_cents += unit * quantity
        if not steps and total_cents == 0:
            unit = facts.get("unit_price_cents") or 0
            count = len(facts.get("employees") or []) or (facts.get("quantity") or 0)
            if isinstance(unit, int) and unit > 0:
                total_cents = unit * max(1, int(count or 1))
        has_money = bool(money_steps) or total_cents > 0
        has_people = bool(facts.get("employees")) or any(
            str(step.get("operation", "")).startswith("identity.") for step in steps
        )
        if snapshot.get("lifecycle"):
            business_type = snapshot["lifecycle"]["mode"]
        elif has_money and not has_people:
            business_type = "procurement"
        elif has_money and has_people:
            # 入职内嵌采购：既是人事流程，也含真实资金动作，必须同时满足财务条件。
            business_type = "onboarding_with_procurement"
        else:
            business_type = snapshot.get("business_type") or "onboarding"
        risk = "low"
        if any(
            s.get("risk") == "high" or (s.get("arguments") or {}).get("permission") == "admin"
            for s in steps
        ):
            risk = "high"
        elif any(s.get("risk") == "medium" for s in steps):
            risk = "medium"
        return business_type, total_cents, risk

    async def _in_visibility_scope(
        self,
        conn,
        row: dict,
        subject,
        *,
        managed_depts: list[str] | None = None,
        subordinates: set[str] | None = None,
    ) -> bool:
        member = await ensure_active_member(conn, subject)
        if row.get("tenant", subject.tenant) != subject.tenant:
            return False
        if row["requester"] == subject.id:
            return True
        onboarding = (row.get("snapshot") or {}).get("onboarding_p5") or {}
        if subject.id in {
            item.get("person_id")
            for item in onboarding.get("hr_records", [])
            if isinstance(item, dict)
        }:
            return True
        if subject.has_role("admin"):
            return True
        snapshot = row.get("snapshot") or {}
        if uses_manager_routing(row) and await can_confirm_purchase(
            self, conn, row, subject, member, snapshot["procurement"]["department_id"]
        ):
            return True
        lifecycle = snapshot.get("lifecycle") or {}
        if lifecycle.get("personnel") and subject.id in {
            lifecycle["subject_id"],
            lifecycle["personnel"]["requester"],
        }:
            return True
        bound = lifecycle.get("role_change_templates")
        if lifecycle.get("personnel") and bound and subject.has_role("team_lead", "security_admin"):
            own = await ensure_active_member(conn, subject)
            destination = bound["templates"][1]["department_id"]
            if own and own["department_id"] == destination:
                return True
        business_type, amount_cents, risk = self._business_metadata(snapshot)
        specialist = (
            subject.has_role("hr")
            and business_type
            in {"onboarding", "onboarding_with_procurement", "offboarding", "role_change"}
        ) or (subject.has_role("finance") and (business_type == "procurement" or amount_cents > 0))
        specialist = (
            specialist
            or (
                subject.has_role("finance")
                and bool(snapshot.get("lifecycle"))
                and any(
                    s.get("operation", "").startswith("money.")
                    for s in snapshot.get("plan", {}).get("steps", [])
                )
            )
            or (
                subject.has_role("security_admin")
                and (
                    risk == "high"
                    or business_type in {"offboarding", "access_change"}
                    or row.get("workflow_version") == 2
                )
            )
        )
        if specialist:
            depts = await managed_departments_for(conn, subject)
            req_dept = await resolve_request_department(conn, subject.tenant, row)
            return bool(req_dept and req_dept in depts)
        if subject.has_role("team_lead"):
            depts = (
                managed_depts
                if managed_depts is not None
                else await managed_departments_for(conn, subject)
            )
            subs = (
                subordinates
                if subordinates is not None
                else await subordinate_ids_for(conn, subject, depts)
            )
            req_dept = await resolve_request_department(conn, subject.tenant, row)
            if not req_dept:
                return False
            if row["requester"] in subs and req_dept in depts:
                return True
            if req_dept and req_dept in depts:
                return True
        return False

    async def readable(self, row, subject, conn=None):
        if row.get("tenant", subject.tenant) != subject.tenant:
            raise ApprovalError(404, "approval_not_found")
        if conn is not None:
            await ensure_active_member(conn, subject)
        lifecycle = (row.get("snapshot") or {}).get("lifecycle") or {}
        participant = lifecycle.get("personnel") and subject.id in {
            lifecycle.get("subject_id"),
            lifecycle["personnel"]["requester"],
        }
        if row["requester"] == subject.id or participant:
            if conn is None:
                async with self.connection() as check_conn:
                    await ensure_active_member(check_conn, subject)
            return
        await self.require(subject, "approval.read", row["id"])
        if conn is not None:
            if not await self._in_visibility_scope(conn, row, subject):
                raise ApprovalError(404, "approval_not_found")
            return
        async with self.connection() as check_conn:
            if not await self._in_visibility_scope(check_conn, row, subject):
                raise ApprovalError(404, "approval_not_found")

    @staticmethod
    def config(request_id):
        return {"configurable": {"thread_id": "approval:" + request_id}}

    async def drive(self, conn, graph, row):
        """Repair any crash window using the persisted snapshot and single decision."""
        if row.get("workflow_version") == 2:
            from core.graph import stages

            state = await stages.sync_graph(self, conn, graph, row)
            current = next(
                (
                    g
                    for g in await stages.gates(conn, row["id"])
                    if g["gate_id"] == row["current_gate"]
                ),
                None,
            )
            if current:
                await stages.waiting(self, conn, row, current)
            subject = self.current_subject(row["requester"], row["tenant"])
            return await stages.view(self, conn, row, subject, state)
        if digest(row["snapshot"]) != row["plan_hash"]:
            raise ApprovalError(409, "approval_plan_changed")
        config = self.config(row["id"])
        state = await graph.aget_state(config)
        if not state.values:
            await graph.ainvoke(
                {
                    "request_id": row["id"],
                    "snapshot": row["snapshot"],
                    "plan_hash": row["plan_hash"],
                    "status": "submitted",
                    "trace": [],
                },
                config,
            )
        elif state.next and state.next != ("approval",):
            # A crash after review or approval checkpoint, before the next node.
            await graph.ainvoke(None, config)
        state = await graph.aget_state(config)
        if state.next == ("approval",) and not any(task.interrupts for task in state.tasks):
            await graph.ainvoke(None, config)
            state = await graph.aget_state(config)
        if row["decision"] and state.next == ("approval",):
            await graph.ainvoke(Command(resume=row["decision"]), config)
        state = await graph.aget_state(config)
        await conn.execute(
            "UPDATE approval_requests SET status=%s WHERE id=%s",
            (state.values["status"], row["id"]),
        )
        row["status"] = state.values["status"]
        return self.view(row, state)

    @staticmethod
    def view(row, state=None):
        expired = datetime.now(UTC) >= row["expires_at"]
        result = {
            key: row[key]
            for key in (
                "id",
                "requester",
                "plan_hash",
                "created_at",
                "expires_at",
                "decision",
                "status",
            )
        }
        result["expired"] = expired
        snapshot = row.get("snapshot") or {}
        from core.graph.business_changes import preview_changes

        result["business_changes"] = preview_changes(snapshot)
        result["business_type"] = (
            "onboarding"
            if snapshot.get("onboarding_p5")
            else "refund"
            if (snapshot.get("procurement") or {}).get("refund")
            else "procurement"
            if snapshot.get("procurement")
            else (snapshot.get("lifecycle") or {}).get("mode", "onboarding")
        )
        if row.get("workflow_version") == 2:
            result.update(workflow_version=2, auto_execute=True, current_gate=row["current_gate"])
        if state is not None:
            result.update(
                {
                    "status": state.values.get("status", row["status"]),
                    "snapshot": row["snapshot"],
                    "trace": state.values.get("trace", []),
                    "next": list(state.next),
                    "report": state.values.get("report"),
                    "interrupted": any(task.interrupts for task in state.tasks),
                    "checkpoint_id": (state.config or {})
                    .get("configurable", {})
                    .get("checkpoint_id"),
                    "recovery_needed": bool(row["decision"] and state.next)
                    or not state.values
                    or row["status"] != state.values.get("status"),
                }
            )
        return result

    async def _decision_context(
        self, conn, row: dict, subject, *, replay: bool = False
    ) -> PolicyContext:
        snapshot = row.get("snapshot") or {}
        business_type, amount_cents, risk = self._business_metadata(snapshot)
        procurement = snapshot.get("procurement") or {}
        frozen_threshold = procurement.get("threshold_cents")
        req_dept = await resolve_request_department(conn, subject.tenant, row)
        managed_depts = await managed_departments_for(conn, subject)
        mentor_only = await is_mentor_only_for(
            conn, subject, row["requester"], req_dept, managed_depts
        )
        qualified = await has_qualified_leader(
            conn,
            subject.tenant,
            req_dept,
            row["requester"],
            candidates=self.approver_candidates() if self.approvers_provider is not None else None,
            amount_cents=amount_cents,
            threshold_cents=frozen_threshold if frozen_threshold is not None else 500_000,
            business_type=business_type,
        )
        existing = row.get("decision") or {}
        # `prior_approvers` 只应包含**之前关口**的签字人（P2 多关口会填充）。
        # 当前关口自己的决定由 `decided_by` 表达：把它也放进 prior_approvers 会让
        # 合法重放和幂等恢复被误判成“跨关口重复签字”（F2 的根因）。
        prior = list((row.get("snapshot") or {}).get("prior_approvers") or [])
        context = PolicyContext(
            business_type=business_type,
            requester_id=row["requester"],
            requester_department=req_dept,
            target_department=req_dept,
            managed_departments=managed_depts or None,
            is_mentor_only=mentor_only or None,
            risk=risk,
            amount_cents=amount_cents if amount_cents > 0 else None,
            threshold_cents=frozen_threshold,
            plan_hash=row["plan_hash"],
            prior_approvers=prior or None,
            has_qualified_approver=qualified,
            idempotent_replay=True if replay else None,
            decided_by=existing.get("actor"),
            decision_operation_id=existing.get("operation_id"),
            currency="CNY" if amount_cents else None,
            requires_security=any(
                (step.get("arguments") or {}).get("permission") == "admin"
                for step in (snapshot.get("plan") or {}).get("steps", [])
            ),
        )
        if self.approvers_provider is not None:
            context.has_qualified_approver = await self.qualified_candidate(conn, row, context)
        return context

    async def qualified_candidate(self, conn, row, context):
        if not context.target_department:
            return False
        directory_qualified = await has_qualified_leader(
            conn,
            row["tenant"],
            context.target_department,
            row["requester"],
            candidates=self.approver_candidates(),
            amount_cents=context.amount_cents or 0,
            threshold_cents=context.threshold_cents or 500_000,
            business_type=context.business_type,
        )
        if not directory_qualified:
            return False
        for candidate in self.approver_candidates():
            current = self.current_subject(candidate.get("id"), row["tenant"])
            if current is None or not current.active or current.id == row["requester"]:
                continue
            if current.has_role("admin"):
                continue
            try:
                await ensure_active_member(conn, current)
                if not await self._in_visibility_scope(conn, row, current):
                    continue
                depts = await managed_departments_for(conn, current)
                ctx = context.model_copy(
                    update={
                        "managed_departments": depts,
                        "has_qualified_approver": True,
                        "idempotent_replay": None,
                        "is_mentor_only": await is_mentor_only_for(
                            conn, current, row["requester"], context.target_department, depts
                        ),
                    }
                )
                decision = await self.policy.authorize(
                    PolicyQuery(
                        subject=current,
                        action="approval.decide",
                        resource=PolicyResource(type="approval_request", id=row["id"]),
                        context=ctx,
                    )
                )
                if decision.allow and not decision.degraded:
                    return True
            except ApprovalError:
                continue
        return False

    @staticmethod
    def _is_replay(row: dict, choice: ApprovalDecision, subject) -> bool:
        """同一关口、同一签字人、同一 operation_id 且决定内容完全一致 = 幂等重放。

        只放宽“重复签字”这一条：身份有效期、部门范围、计划哈希、职责分离仍要重新校验。
        """
        stored = row.get("decision") or {}
        if not stored or stored.get("actor") != subject.id:
            return False
        if stored.get("operation_id") != choice.operation_id:
            return False
        if stored.get("payload_hash"):
            return stored["payload_hash"] == digest(
                {"actor": subject.id, "choice": choice.model_dump(mode="json")}
            )
        # Legacy decisions did not retain a digest of the original reason. Only
        # a literal, unchanged stored reason can be verified; recovery remains
        # available without creating another signature.
        return (
            stored.get("decision") == choice.decision
            and stored.get("plan_hash") == choice.plan_hash
            and stored.get("reason") == choice.reason
        )

    async def validate_request_facts(self, subject, facts, conn=None):
        """Resolve user-supplied department/resource references against trusted directories."""
        if subject.has_role("admin"):
            return
        if conn is None:
            async with self.connection() as check_conn:
                return await self.validate_request_facts(subject, facts, conn=check_conn)
        member = await ensure_active_member(conn, subject)
        # Existing development admins keep the explicit initialization compatibility.
        department = facts.get("department_id") or (member or {}).get("department_id")
        if not department:
            raise ApprovalError(403, "request_department_required")
        dept = await (
            await conn.execute(
                "SELECT id FROM org_departments WHERE tenant=%s AND id=%s AND active",
                (subject.tenant, department),
            )
        ).fetchone()
        if dept is None:
            raise ApprovalError(403, "request_department_unknown")
        if subject.has_role("team_lead", "hr", "finance", "security_admin"):
            allowed = await managed_departments_for(conn, subject)
        else:
            allowed = [(member or {}).get("department_id")]
        if department not in allowed:
            raise ApprovalError(403, "request_department_forbidden")
        for kind, collection in (("repo_id", "repos"), ("project_id", "projects")):
            resource = facts.get(kind)
            if not resource:
                continue
            owner = await (
                await conn.execute(
                    "SELECT 1 FROM org_systems s JOIN org_members m "
                    "ON m.tenant=s.tenant AND m.id=s.owner_id "
                    "WHERE s.tenant=%s AND s.department_id=%s AND s.kind=%s "
                    "AND s.resource_id=%s AND m.active",
                    (subject.tenant, department, kind, resource),
                )
            ).fetchone()
            if owner is None:
                raise ApprovalError(403, "request_resource_forbidden_or_unknown")
            state = await (
                await conn.execute(
                    "SELECT state->%s->%s AS resource FROM mockcorp_state WHERE tenant=%s",
                    (collection, resource, subject.tenant),
                )
            ).fetchone()
            if state is None or state["resource"] is None:
                raise ApprovalError(403, "request_resource_forbidden_or_unknown")
        if facts.get("assignment_ticket_ids"):
            state = await (
                await conn.execute(
                    "SELECT e.key FROM mockcorp_state m "
                    "CROSS JOIN LATERAL jsonb_each(m.state->'tickets') e "
                    "WHERE m.tenant=%s AND e.key=ANY(%s) AND e.value->>'project_id'=%s",
                    (subject.tenant, facts["assignment_ticket_ids"], facts.get("project_id")),
                )
            ).fetchall()
            if {item["key"] for item in state} != set(facts["assignment_ticket_ids"]):
                raise ApprovalError(403, "request_resource_forbidden_or_unknown")

    async def create(
        self,
        request,
        subject,
        creation_key,
        prepare,
        *,
        replay_fingerprint=None,
        correction_id=None,
    ):
        await self.require(subject, "approval.create")
        if creation_key.startswith(("p7o:", "p8c:")):
            raise ApprovalError(409, "creation_key_reserved")
        if correction_id:
            creation_key = "p8c:" + uuid5(NAMESPACE_URL, creation_key).hex
        # Key scope includes requester and tenant; caller cannot select an existing thread.
        request_id = str(
            uuid5(NAMESPACE_URL, json.dumps([subject.tenant, subject.id, creation_key]))
        )
        input_hash = digest(request.model_dump(mode="json"))
        replay_version, replay_hash = replay_fingerprint or (None, None)
        async with self.session(
            request_id, wait_for_lock=replay_fingerprint is not None or correction_id is not None
        ) as (
            conn,
            graph,
        ):
            await ensure_active_member(conn, subject)
            cursor = await conn.execute(
                "SELECT * FROM approval_requests WHERE id=%s", (request_id,)
            )
            existing = await cursor.fetchone()
            if existing:
                relation = await (
                    await conn.execute(
                        "SELECT id FROM workspace_corrections WHERE tenant=%s AND result_id=%s",
                        (subject.tenant, request_id),
                    )
                ).fetchone()
                if correction_id != (relation["id"] if relation else None):
                    raise ApprovalError(409, "correction_operation_conflict")
                if replay_fingerprint is None:
                    matches_confirmation = existing["input_hash"] == input_hash
                elif existing.get("replay_hash_version") is None:
                    # Legacy rows prove only the exact normalized envelope that
                    # was hashed at creation. Do not infer omitted fields from
                    # created_at or rewrite their historical input_hash.
                    matches_confirmation = existing["input_hash"] == input_hash
                else:
                    matches_confirmation = (
                        existing["replay_hash_version"] == replay_version
                        and existing["replay_hash"] == replay_hash
                    )
                if not matches_confirmation:
                    raise ApprovalError(409, "creation_key_payload_mismatch")
                if getattr(self, "_caller_connection", None) is not None:
                    await self.readable(existing, subject, conn=conn)
                    return {"id": existing["id"], "status": existing["status"]}
                if existing.get("workflow_version") == 2:
                    from core.graph import stages

                    return await stages.view(self, conn, existing, subject)
                if existing["decision"] and self.approvers_provider is not None:
                    original = self.current_subject(
                        existing["decision"].get("actor"), subject.tenant
                    )
                    if original is None:
                        raise ApprovalError(403, "approval_authority_revoked")
                    await self.readable(existing, original, conn=conn)
                    ctx = await self._decision_context(conn, existing, original, replay=True)
                    await self.require(original, "approval.decide", request_id, context=ctx)
                return await self.drive(conn, graph, existing)
            async with conn.transaction():
                if correction_id:
                    from core.graph.corrections import bind_submission

                    business = getattr(request, "business_type", "onboarding")
                    await bind_submission(
                        conn,
                        self,
                        subject,
                        correction_id,
                        "approval",
                        business,
                        request_id,
                        input_hash,
                    )
                prepared = await prepare()
                snapshot = prepared.snapshot if isinstance(prepared, PreparedApproval) else prepared
                if snapshot.get("status") != "awaiting_approval":
                    return {"status": snapshot["status"], "snapshot": snapshot}
                row = await self.persist_prepared(
                    conn,
                    request,
                    subject,
                    creation_key,
                    prepared,
                    request_id,
                    input_hash,
                    replay_version=replay_version,
                    replay_hash=replay_hash,
                )
                if correction_id:
                    from core.graph.corrections import complete_submission

                    await complete_submission(
                        conn, self, subject, correction_id, request_id, input_hash
                    )
            if getattr(self, "_caller_connection", None) is not None:
                return {"id": row["id"], "status": row["status"]}
            return await self.drive(conn, graph, row)

    async def persist_seat_rebind(self, subject, *, case_id, prepared):
        """Persist an internal, already confirmed case on its caller's transaction."""
        from core.assets.workflow import _seat_resource, checked_seat_case

        if getattr(self, "_caller_connection", None) is None or not isinstance(
            prepared, PreparedApproval
        ):
            raise ApprovalError(409, "seat_aftercare_transaction_required")
        case = prepared.snapshot.get("seat_aftercare") or {}
        if case.get("kind") or case.get("case_id") != case_id or len(prepared.plan.steps) != 1:
            raise ApprovalError(409, "seat_aftercare_contract_invalid")
        conn = self._caller_connection
        saved = await checked_seat_case(self, conn, subject, case, lock=True)
        step = prepared.plan.steps[0]
        args, resource = await _seat_resource(
            self, conn, subject, case, step.arguments["snapshot_id"]
        )
        if (
            args != step.arguments
            or prepared.snapshot.get("asset_bindings") != {step.id: resource}
            or prepared.snapshot.get("plan") != prepared.plan.model_dump(mode="json")
        ):
            raise ApprovalError(409, "seat_aftercare_contract_changed")
        request_id = str(uuid5(NAMESPACE_URL, f"caseflow:seat-rebind:{subject.tenant}:{case_id}"))
        return await self.persist_prepared(
            conn,
            None,
            subject,
            case_id,
            prepared,
            request_id,
            saved["input_hash"],
            _seat_case_id=case_id,
        )

    async def persist_seat_stop(self, subject, *, case_id, claim_id, prepared):
        from core.assets.operations import SEAT_UNBIND
        from core.assets.workflow import _seat_resource, checked_seat_stop

        conn = getattr(self, "_caller_connection", None)
        if conn is None or not isinstance(prepared, PreparedApproval):
            raise ApprovalError(409, "seat_aftercare_transaction_required")
        case = prepared.snapshot.get("seat_aftercare") or {}
        if case.get("case_id") != case_id or case.get("claim_id") != claim_id:
            raise ApprovalError(409, "seat_aftercare_contract_invalid")
        if len(prepared.plan.steps) != 1 or prepared.plan.steps[0].operation != SEAT_UNBIND:
            raise ApprovalError(409, "seat_aftercare_contract_invalid")
        # Take the stock lock before the claim or approval rows; the provider uses this order.
        await conn.execute(
            "SELECT tenant FROM mockcorp_state WHERE tenant=%s FOR UPDATE", (subject.tenant,)
        )
        saved = await checked_seat_stop(conn, subject, case, lock=True)
        step = prepared.plan.steps[0]
        args, resource = await _seat_resource(
            self, conn, subject, case, step.arguments["snapshot_id"]
        )
        if (
            args != step.arguments
            or prepared.snapshot.get("asset_bindings") != {step.id: resource}
            or prepared.snapshot.get("plan") != prepared.plan.model_dump(mode="json")
        ):
            raise ApprovalError(409, "seat_aftercare_contract_changed")
        request_id = str(
            uuid5(NAMESPACE_URL, f"caseflow:seat-stop:{subject.tenant}:{case_id}:{claim_id}")
        )
        row = await self.persist_prepared(
            conn,
            None,
            subject,
            request_id,
            prepared,
            request_id,
            saved["input_hash"],
            _seat_case_id=case_id,
        )
        await conn.execute(
            "UPDATE procurement_seat_refund_claims SET asset_request_id=%s "
            "WHERE tenant=%s AND case_id=%s AND id=%s",
            (request_id, subject.tenant, case_id, claim_id),
        )
        return row

    async def persist_prepared(
        self,
        conn,
        request,
        subject,
        creation_key,
        prepared,
        request_id,
        input_hash,
        *,
        replay_version=None,
        replay_hash=None,
        _seat_case_id=None,
    ):
        """Persist on the caller's connection; caller owns locking and outer transaction.

        Checkpoints advance only after the caller commits all associated business facts.
        Existing create and procurement revisions use exactly the same gate/audit writer.
        """
        snapshot = prepared.snapshot if isinstance(prepared, PreparedApproval) else prepared
        seat_case = snapshot.get("seat_aftercare")
        if bool(seat_case) != bool(_seat_case_id) or (
            _seat_case_id
            and (self._caller_connection is not conn or seat_case.get("case_id") != _seat_case_id)
        ):
            raise ApprovalError(403, "asset_aftercare_requires_verified_case")
        auto_execute = bool(seat_case) or getattr(request, "auto_execute", False)
        procurement = bool(snapshot.get("procurement")) and not snapshot.get("onboarding_p5")
        if procurement:
            # P7: the plan is built from a server-fetched quote during `prepare()`,
            # so there is no client preview digest to bind. The confirmation is
            # the total the requester saw (`expected_total_cents`), and
            # `prepare()` refuses to return a snapshot unless it matches.
            auto_execute = True
        if (
            auto_execute
            and not procurement
            and not seat_case
            and (
                not isinstance(prepared, PreparedApproval)
                or getattr(request, "confirmed_plan_digest", None) != digest(snapshot["plan"])
            )
        ):
            raise ApprovalError(409, "confirmed_plan_changed")
        if auto_execute and not procurement and not seat_case:
            from core.graph.stages import verify_confirmation

            verify_confirmation(self, request, subject, prepared.plan, snapshot)
        if self.approvers_provider is not None and not procurement:
            await self.validate_request_facts(subject, snapshot.get("facts") or {}, conn=conn)
        payload = None
        if isinstance(prepared, PreparedApproval):
            if self.cipher is None:
                raise ApprovalError(503, "execution_key_not_configured")
            snapshot = {
                **snapshot,
                "execution_plan_hash": digest(prepared.plan.model_dump(mode="json")),
            }
            payload = self.cipher.seal(prepared.plan, subject.tenant, request_id)
        # Only the server-generated, redacted result crosses this boundary.
        plan_hash = digest(snapshot)
        request_expires_at = datetime.now(UTC) + timedelta(hours=self.ttl_hours)
        if snapshot.get("onboarding_p5"):
            effective_at = datetime.fromisoformat(snapshot["onboarding_p5"]["effective_at"])
            request_expires_at = max(
                request_expires_at, effective_at + timedelta(hours=self.ttl_hours)
            )
        # Business row and its audit entry share one transaction: a crash between
        # them must not leave a request nobody can account for. Checkpoint
        # advancement (drive) stays outside; it is re-entrant and `recover()`
        # rebuilds it from the committed snapshot.
        async with conn.transaction():
            await conn.execute(
                "INSERT INTO approval_requests "
                "(id,tenant,requester,creation_key,input_hash,plan_hash,snapshot,"
                "expires_at,execution_payload,replay_hash_version,replay_hash) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    request_id,
                    subject.tenant,
                    subject.id,
                    creation_key,
                    input_hash,
                    plan_hash,
                    Jsonb(snapshot),
                    request_expires_at,
                    payload,
                    replay_version,
                    replay_hash,
                ),
            )
            if auto_execute:
                from core.graph import stages

                new_row = await self.row(conn, request_id, subject)
                await stages.initialize(self, conn, new_row, prepared.plan, subject)
            await self.audit.append(
                conn,
                subject.tenant,
                f"user:{subject.id}",
                "approval.submit",
                {
                    "plan_hash": plan_hash,
                    "status": snapshot.get("status"),
                    "steps": len(snapshot.get("plan", {}).get("steps", [])),
                    "evidence": [e.get("chunk_id") for e in snapshot.get("evidence", [])],
                },
                request_id=request_id,
            )
        return await self.row(conn, request_id, subject)

    async def get(self, request_id, subject):
        from core.procurement.manual_closure import visible_batch_ids

        can_resolve = await self.permitted(subject, "approval.resolve")
        can_resolve_request = await self.permitted(subject, "approval.resolve", request_id)
        visible_batches = await visible_batch_ids(self, subject, request_id)
        async with self.session() as (conn, graph):
            row = await self.row(conn, request_id, subject)
            await self.readable(row, subject, conn=conn)
            if row.get("workflow_version") == 2:
                from core.graph import stages

                return await stages.view(
                    self,
                    conn,
                    row,
                    subject,
                    can_resolve=can_resolve,
                    can_resolve_request=can_resolve_request,
                    visible_batches=visible_batches,
                )
            state = await graph.aget_state(self.config(request_id))
            result = self.view(row, state)
            cursor = await conn.execute(
                "SELECT journal FROM execution_runs WHERE request_id=%s", (request_id,)
            )
            execution = await cursor.fetchone()
            result["execution"] = execution["journal"] if execution else None
            result["executable"] = bool(row.get("execution_payload"))
            req_dept = await resolve_request_department(conn, subject.tenant, row)
            business_type, amount_cents, _risk = self._business_metadata(row["snapshot"])
            qualified = await has_qualified_leader(
                conn,
                subject.tenant,
                req_dept,
                row["requester"],
                candidates=self.approver_candidates()
                if self.approvers_provider is not None
                else None,
                amount_cents=amount_cents,
                business_type=business_type,
            )
            if not qualified and not row.get("decision"):
                result["routing_status"] = "pending_assignment"
            if self.approvers_provider is not None and not row.get("decision"):
                context = await self._decision_context(conn, row, subject)
                if not context.has_qualified_approver:
                    result["routing_status"] = "pending_assignment"
            from core.graph.business_projection import project as business_projection

            result["business"] = business_projection(result)
            return result

    @staticmethod
    def list_summary(snapshot):
        """Business labels from the frozen, redacted snapshot; never expose the roster."""
        facts = snapshot.get("facts") or {}
        procurement = snapshot.get("procurement")
        if procurement:
            from core.procurement.intake import ProcurementContext, manifest

            return manifest(ProcurementContext.model_validate(procurement))
        return {
            "role": facts.get("role"),
            "employee_count": len(facts.get("employees") or []),
            "repo_id": facts.get("repo_id"),
            "project_id": facts.get("project_id"),
        }

    async def list(self, subject, limit: int = 100):
        can_read_others = await self.permitted(subject, "approval.read")
        async with self.session() as (conn, _):
            await ensure_active_member(conn, subject)
            managed = await managed_departments_for(conn, subject)
            subs = await subordinate_ids_for(conn, subject, managed)
            rows = await (
                await conn.execute(
                    "SELECT a.*, e.journal AS execution FROM approval_requests a "
                    "LEFT JOIN execution_runs e ON e.request_id=a.id WHERE a.tenant=%s "
                    "ORDER BY a.created_at DESC, a.id DESC",
                    (subject.tenant,),
                )
            ).fetchall()
            result = []
            todo_sources = {}
            for row in rows:
                if row["requester"] != subject.id and not can_read_others:
                    continue
                if await self._in_visibility_scope(
                    conn, row, subject, managed_depts=managed, subordinates=subs
                ):
                    item = self._list_item(row)
                    if row.get("workflow_version") == 2:
                        from core.graph import stages

                        projected = await stages.view(self, conn, row, subject)
                        item.update(
                            {
                                key: projected[key]
                                for key in (
                                    "status",
                                    "current_gate",
                                    "can_decide",
                                    "candidate_ids",
                                    "waiting_reason",
                                    "business",
                                    "manually_closed",
                                    "manual_closure",
                                )
                                if key in projected
                            }
                        )
                    result.append(item)
                    if not item.get("manually_closed"):
                        todo_sources[row["id"]] = row
                    if len(result) >= limit:
                        break
            if todo_sources and subject.has_role("finance", "admin"):
                from core.procurement.seat_refund_workflow import actionable_todos

                todos = await actionable_todos(conn, self, subject, todo_sources)
                for item in result:
                    if item["id"] in todos:
                        item["seat_refund_todo"] = todos[item["id"]]
            return result

    @staticmethod
    def list_execution(execution: dict | None) -> dict | None:
        """Scoped execution status and summary for list views; never expose raw journals."""
        if not isinstance(execution, dict):
            return None
        projected: dict[str, object] = {"status": execution.get("status")}
        if "compensation_executed" in execution:
            projected["compensation_executed"] = bool(execution["compensation_executed"])
        summary = execution.get("summary")
        if isinstance(summary, dict):
            allowed = (
                "completed",
                "failed",
                "compensated",
                "retained",
                "not_started",
                "unknown",
                "compensation_unknown",
                "manual",
            )
            projected["summary"] = {
                key: [str(step_id) for step_id in summary[key]]
                for key in allowed
                if isinstance(summary.get(key), list)
            }
        return projected

    def _list_item(self, row) -> dict:
        return {
            **self.view(row),
            "execution": self.list_execution(row["execution"]),
            "summary": self.list_summary(row["snapshot"]),
        }

    async def readable_request_ids(self, subject) -> set[str]:
        """供 Trace 详情授权使用：不依赖“最新 100 条”列表（F7）。"""
        await self.require(subject, "approval.read")
        async with self.session() as (conn, _):
            await ensure_active_member(conn, subject)
            managed_depts = (
                await managed_departments_for(conn, subject)
                if subject.has_role("team_lead")
                else []
            )
            subordinates = (
                await subordinate_ids_for(conn, subject, managed_depts)
                if subject.has_role("team_lead")
                else set()
            )
            rows = await (
                await conn.execute(
                    "SELECT a.* FROM approval_requests a WHERE a.tenant=%s",
                    (subject.tenant,),
                )
            ).fetchall()
            allowed: set[str] = set()
            for row in rows:
                if await self._in_visibility_scope(
                    conn,
                    row,
                    subject,
                    managed_depts=managed_depts,
                    subordinates=subordinates,
                ):
                    allowed.add(row["id"])
            return allowed

    async def decide(self, request_id, choice: ApprovalDecision, subject):
        async with self.session(request_id) as (conn, graph):
            await ensure_active_member(conn, subject)
            row = await self.row(conn, request_id, subject)
            if row["requester"] == subject.id:
                raise ApprovalError(403, "self_approval_forbidden")
            await self.readable(row, subject, conn=conn)
            if row.get("workflow_version") == 2:
                from core.graph import stages

                return await stages.decide(self, conn, graph, row, choice, subject)
            if choice.gate_id is not None:
                raise ApprovalError(409, "legacy_request_has_no_stage_gate")
            replay = self._is_replay(row, choice, subject)
            ctx = await self._decision_context(conn, row, subject, replay=replay)
            await self.require(subject, "approval.decide", request_id, context=ctx)
            if row["plan_hash"] != choice.plan_hash or digest(row["snapshot"]) != row["plan_hash"]:
                raise ApprovalError(409, "approval_plan_changed")
            reason = Redactor(choice.reason).clean(choice.reason)
            decision = {
                **choice.model_dump(),
                "reason": reason,
                "actor": subject.id,
                "payload_hash": digest(
                    {"actor": subject.id, "choice": choice.model_dump(mode="json")}
                ),
            }
            if row["decision"]:
                # 同一 operation_id + 相同内容的重放直接返回原结果，不新增决定、审计或副作用。
                if replay:
                    return await self.drive(conn, graph, row)
                # 已经有人决定过：无论新 payload 是什么，都不能改写赢家。
                raise ApprovalError(409, "approval_already_decided")
            else:
                if datetime.now(UTC) >= row["expires_at"]:
                    raise ApprovalError(409, "approval_expired")
                decision["decided_at"] = datetime.now(UTC).isoformat()
                # Decision intent and its audit entry commit together. The graph resume
                # below is re-entrant: a crash after commit is repaired by `drive()`
                # from the persisted decision, never by a second external effect.
                async with conn.transaction():
                    await conn.execute(
                        "UPDATE approval_requests SET decision=%s WHERE id=%s",
                        (Jsonb(decision), request_id),
                    )
                    row["decision"] = decision
                    await self.audit.append(
                        conn,
                        subject.tenant,
                        f"user:{subject.id}",
                        "approval.decide",
                        {
                            "decision": choice.decision,
                            "plan_hash": row["plan_hash"],
                            "reason": reason,
                            "requester": row["requester"],
                        },
                        request_id=request_id,
                    )
            return await self.drive(conn, graph, row)

    async def recover(self, request_id, subject):
        """推进“决定已提交、checkpoint 未推进”的崩溃窗口。

        恢复不是第二次签字：已存在的决定必须原样保留。原签字人本人恢复时按同关口
        幂等重放处理；其他人恢复必须额外具备 `recovery.authorize`，且仍受当前身份与
        可见范围约束——撤权的人不能借恢复绕过授权。
        """
        async with self.session(request_id) as (conn, graph):
            await ensure_active_member(conn, subject)
            row = await self.row(conn, request_id, subject)
            await self.readable(row, subject, conn=conn)
            if row.get("workflow_version") == 2:
                from core.graph import stages

                await self.require(
                    subject,
                    "approval.create" if row["requester"] == subject.id else "recovery.authorize",
                    request_id,
                )
                if row["snapshot"].get("procurement"):
                    from core.procurement.manual_closure import require_open

                    await require_open(conn, subject.tenant, row["id"])
                if row["status"] not in stages.TERMINAL:
                    async with conn.transaction():
                        await stages.queue(conn, row, subject)
                        await stages.event(
                            conn,
                            row,
                            "recover:" + str(row["current_gate"]),
                            "recovery_queued",
                            actor=subject.id,
                        )
                return await stages.view(self, conn, row, subject)
            if row["decision"]:
                same_actor = row["decision"].get("actor") == subject.id
                if same_actor:
                    ctx = await self._decision_context(conn, row, subject, replay=True)
                    await self.require(subject, "approval.decide", request_id, context=ctx)
                else:
                    ctx = await self._decision_context(conn, row, subject)
                    await self.require(subject, "recovery.authorize", request_id, context=ctx)
                    if self.approvers_provider is not None:
                        original = self.current_subject(
                            row["decision"].get("actor"), subject.tenant
                        )
                        if original is None:
                            raise ApprovalError(403, "approval_authority_revoked")
                        await self.readable(row, original, conn=conn)
                        original_ctx = await self._decision_context(
                            conn, row, original, replay=True
                        )
                        await self.require(
                            original, "approval.decide", request_id, context=original_ctx
                        )
            else:
                action = (
                    "approval.create" if row["requester"] == subject.id else "recovery.authorize"
                )
                await self.require(subject, action, request_id)
            if digest(row["snapshot"]) != row["plan_hash"]:
                raise ApprovalError(409, "approval_plan_changed")
            return await self.drive(conn, graph, row)
