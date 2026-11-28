"""Durable sequential executor. Persist intent before IO; replay with the same key."""

import asyncio
import random
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from apps.mockcorp.preview import SCHEMAS
from psycopg.types.json import Jsonb
from pydantic import ValidationError

from core.graph.approval_service import ApprovalError, digest
from core.graph.contracts import Ref
from core.memory.organization import ensure_active_member
from core.obs.privacy import label
from core.obs.runtime import span
from core.policy.opa_client import PolicyContext, PolicyQuery, PolicyResource, PolicySubject
from core.procurement.manual_closure import CLOSED_OUTCOME_SQL
from core.tools.payload import ConstrainedExecutionGrant
from core.tools.saga import Saga, summarize

ALLOCATION_OUTCOME_UNKNOWN = "procurement_allocation_outcome_unknown"


def is_allocation_bind(row, operation):
    snapshot = row["snapshot"]
    return (
        operation == "money.bind_seat"
        and bool(snapshot.get("procurement"))
        and not snapshot.get("onboarding_p5")
    )


# Match Python truthiness for JSON values, including missing keys.
JSON_FALSEY_SQL = "('null'::jsonb,'false'::jsonb,'0'::jsonb,'\"\"'::jsonb,'[]'::jsonb,'{}'::jsonb)"
ALLOCATION_REQUEST_SQL = (
    f"COALESCE(a.snapshot->'procurement' NOT IN {JSON_FALSEY_SQL},false) "
    f"AND NOT COALESCE(a.snapshot->'onboarding_p5' NOT IN {JSON_FALSEY_SQL},false)"
)
ALLOCATION_BIND_SQL = f"step->>'operation'='money.bind_seat' AND {ALLOCATION_REQUEST_SQL}"
UNRESOLVED_OUTCOME = (
    f"a.workflow_version=2 AND {CLOSED_OUTCOME_SQL} AND EXISTS (SELECT 1 FROM "
    "jsonb_array_elements(COALESCE(r.journal->'steps', '[]'::jsonb)) AS step "
    "WHERE step @> '{\"outcome_unknown\":true}'::jsonb AND NOT COALESCE("
    f"{ALLOCATION_BIND_SQL} AND ("
    "j.status IN ('blocked','completed') OR EXISTS (SELECT 1 FROM workflow_events e "
    "WHERE e.tenant=a.tenant AND e.request_id=a.id "
    "AND e.event_key='allocation_check:' || (step->>'step_id'))),false))"
)


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 4  # Initial attempt + at most three retries, across restarts.
    base_delay: float = 0.5
    max_delay: float = 8
    max_inline_delay: float = 5

    def delay(self, attempt, retry_after=0):
        ceiling = min(self.max_delay, self.base_delay * 2 ** (attempt - 1))
        return max(retry_after, ceiling * random.uniform(0.75, 1.0))


def idempotency_key(tenant, request_id, plan_hash, step, arguments):
    # Include the resolved target/payload, operation and immutable plan version.
    return "cf7:" + digest([tenant, request_id, plan_hash, step.id, step.operation, arguments])


class ExecutionService:
    def __init__(
        self,
        approvals,
        gateway,
        retry=None,
        *,
        identity_guard=None,
        grant=None,
        step_guard=None,
        grant_factory=None,
        authorization_expires_at=None,
        abort_on_policy_outage=False,
    ):
        self.approvals, self.gateway = approvals, gateway
        self.retry = retry or RetryPolicy()
        self.identity_guard = identity_guard
        self.grant: ConstrainedExecutionGrant | None = grant
        # 每次远程调用前执行；用于重新校验批准人/授权人当前仍有效的撤销规则。
        self.step_guard = step_guard
        self.grant_factory = grant_factory
        self.authorization_expires_at = authorization_expires_at
        # 后台执行（有持久授权）时，策略引擎 degraded 必须中止并退避，而不是静默继续。
        self.abort_on_policy_outage = abort_on_policy_outage

    def _step_auth(self, subject):
        """Return (policy subject, policy context) for a step or compensation call.

        P1：执行阶段不再以申请人身份直接持有底层写权限，而是使用绑定本次批准计划
        的受限服务主体（`system_executor` + `ConstrainedExecutionGrant`）。
        缺少授权时一律拒绝，避免内部执行器绕过服务授权边界。
        """
        if self.grant is None:
            raise ApprovalError(403, "execution_grant_required")
        if self.grant.is_expired():
            raise ApprovalError(403, "execution_grant_expired")
        return (
            self.grant.to_service_subject(),
            PolicyContext(
                plan_hash=self.grant.plan_hash,
                service_grant=self.grant.to_opa_grant(),
            ),
        )

    async def _issue_grant(self, conn, row, plan, subject):
        stored = await (
            await conn.execute(
                "SELECT * FROM execution_authorizations WHERE request_id=%s", (row["id"],)
            )
        ).fetchone()
        if stored:
            if stored["revoked_at"]:
                raise ApprovalError(403, "execution_grant_revoked")
            try:
                self.grant = self.approvals.cipher.open_grant(
                    stored["credential"],
                    tenant=subject.tenant,
                    request_id=row["id"],
                    plan_hash=row["plan_hash"],
                )
            except ValueError as exc:
                raise ApprovalError(403, "execution_grant_invalid_or_expired") from exc
            if (
                stored["tenant"] != self.grant.tenant
                or stored["plan_hash"] != self.grant.plan_hash
                or stored["approved_by"] != self.grant.approved_by
                or stored["authorized_by"] != self.grant.authorized_by
                or stored["issued_at"] != datetime.fromisoformat(self.grant.issued_at)
                or stored["expires_at"] != datetime.fromisoformat(self.grant.expires_at)
            ):
                raise ApprovalError(403, "execution_grant_binding_mismatch")
            return self.grant
        if self.grant is not None:
            if self.grant.is_expired():
                raise ApprovalError(403, "execution_grant_expired")
        elif self.grant_factory is not None:
            self.grant = self.grant_factory(row, plan, subject)
        else:
            decision = row.get("decision") or {}
            approver = self.approvals.current_subject(decision.get("actor"), subject.tenant)
            self.grant = ConstrainedExecutionGrant.issue(
                tenant=subject.tenant,
                request_id=row["id"],
                plan_hash=row["plan_hash"],
                plan=plan,
                approved_by=decision.get("actor") or subject.id,
                authorized_by=subject.id,
                expires_at=min(
                    row["expires_at"],
                    datetime.now(UTC) + timedelta(hours=24),
                    self.authorization_expires_at or row["expires_at"],
                ),
                approval_subject=approver.model_dump(mode="json") if approver else {},
                authorization_subject=subject.model_dump(mode="json"),
            )
        grant = self.grant
        if (grant.tenant, grant.request_id, grant.plan_hash) != (
            subject.tenant,
            row["id"],
            row["plan_hash"],
        ):
            raise ApprovalError(403, "execution_grant_binding_mismatch")
        async with conn.transaction():
            await conn.execute(
                "INSERT INTO execution_authorizations "
                "(request_id,tenant,plan_hash,credential,approved_by,authorized_by,"
                "issued_at,expires_at) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    row["id"],
                    subject.tenant,
                    row["plan_hash"],
                    self.approvals.cipher.seal_grant(grant),
                    grant.approved_by,
                    grant.authorized_by,
                    grant.issued_at,
                    grant.expires_at,
                ),
            )
        return self.grant

    async def check_runtime(self, conn, subject):
        """Current revocation and policy checks apply to forward and undo calls alike."""
        grant = self.grant
        if grant is None:
            raise ApprovalError(403, "execution_grant_required")
        self._step_auth(subject)
        if grant.plan_version == 2:
            from core.graph import stages

            row = await self.approvals.row(conn, grant.request_id, subject)
            gate = next(
                g for g in await stages.gates(conn, row["id"]) if g["gate_id"] == grant.gate_id
            )
            await stages.verify_runtime(self.approvals, conn, row, gate, grant)
            return
        stored = await (
            await conn.execute(
                "SELECT credential,revoked_at,expires_at FROM execution_authorizations "
                "WHERE request_id=%s AND tenant=%s",
                (grant.request_id, grant.tenant),
            )
        ).fetchone()
        if not stored or stored["revoked_at"]:
            raise ApprovalError(403, "execution_grant_revoked")
        if stored["expires_at"] <= datetime.now(UTC):
            raise ApprovalError(403, "execution_grant_expired")
        try:
            current_grant = self.approvals.cipher.open_grant(
                stored["credential"],
                tenant=grant.tenant,
                request_id=grant.request_id,
                plan_hash=grant.plan_hash,
            )
        except ValueError as exc:
            raise ApprovalError(403, "execution_grant_invalid_or_expired") from exc
        if current_grant != grant:
            raise ApprovalError(403, "execution_grant_changed")
        row = await self.approvals.row(conn, grant.request_id, subject)
        if row["plan_hash"] != grant.plan_hash or digest(row["snapshot"]) != grant.plan_hash:
            raise ApprovalError(409, "execution_plan_changed")
        for actor in {row["requester"], grant.approved_by, grant.authorized_by}:
            await ensure_active_member(
                conn, PolicySubject(id=actor, role="employee", tenant=grant.tenant)
            )
        if self.approvals.approvers_provider is not None:
            for actor, expected in (
                (grant.approved_by, grant.approval_subject),
                (grant.authorized_by, grant.authorization_subject),
            ):
                current = self.approvals.current_subject(actor, grant.tenant)
                if (
                    current is None
                    or not current.active
                    or current.model_dump(mode="json") != expected
                ):
                    raise ApprovalError(403, "execution_authority_changed")
            approver = self.approvals.current_subject(grant.approved_by, grant.tenant)
            await self.approvals.readable(row, approver, conn=conn)
            ctx = await self.approvals._decision_context(conn, row, approver, replay=True)
            await self.approvals.require(approver, "approval.decide", row["id"], context=ctx)
            authorizer = self.approvals.current_subject(grant.authorized_by, grant.tenant)
            await self.approvals.readable(row, authorizer, conn=conn)
            await self.approvals.require(authorizer, "approval.execute", row["id"])

    def assert_step_authorized(self, step, arguments: dict | None = None) -> None:
        """执行期自检：授权覆盖了该步骤，且计划里声明的参数未被替换。

        绑定的是**计划中声明的**参数（`Ref` 占位符规范化后），而不是解析后的实际值：
        解析值来自同一份已批准计划的前序供应方结果，改它需要先改计划，而计划由
        `plan_hash` 绑定。真正的“目标/参数换用”防线在供应方一侧——网关每次调用
        都为**解析后的真实参数**单独签发并签名调用授权，供应方逐字复核摘要。
        """
        if self.grant is None:
            return
        if step.operation not in self.grant.allowed_operations:
            raise ApprovalError(403, "execution_grant_operation_not_allowed")
        expected = self.grant.step_digest(step.id)
        if expected is None:
            raise ApprovalError(403, "execution_grant_step_not_allowed")
        from core.tools.grant import arguments_digest
        from core.tools.payload import _plain

        declared = {key: _plain(value) for key, value in step.arguments.items()}
        if arguments_digest(step.operation, declared) != expected:
            raise ApprovalError(403, "execution_grant_arguments_changed")

    @staticmethod
    def can_continue(plan, journal):
        return (
            journal is None
            or journal["status"]
            in {
                "running",
                "retry_waiting",
                "compensating",
                "compensation_waiting",
            }
            or (
                plan.saga_version == 1
                and "saga" not in journal
                and journal["status"]
                in {
                    "compensation_required",
                    "human_required",
                    "retry_exhausted",
                    "partial_success",
                }
            )
        )

    async def execute(self, request_id, subject):
        # The same lock protects decisions, recovery, execution and reconciliation.
        async with self.approvals.session(request_id) as (conn, graph):
            prepared = await self.prepare(conn, graph, request_id, subject)
            return await self.run_prepared(conn, *prepared, subject)

    async def prepare(self, conn, graph, request_id, subject):
        """Validate under the caller-owned request lock, before recording execution consent."""
        service = self.approvals
        await ensure_active_member(conn, subject)
        row = await service.row(conn, request_id, subject)
        if row.get("workflow_version") == 2:
            raise ApprovalError(409, "stage_workflow_runs_automatically")
        if not await service._in_visibility_scope(conn, row, subject):
            raise ApprovalError(404, "approval_not_found")
        if self.identity_guard is None:
            await service.require(subject, "approval.execute", request_id)
        else:
            decision = await self.authorize(
                PolicyQuery(
                    subject=subject,
                    action="approval.execute",
                    resource=PolicyResource(type="approval_request", id=request_id),
                )
            )
            if not decision.allow:
                # degraded 已在 authorize() 里转成可退避的 503；到这里是确定性的拒绝。
                raise ApprovalError(403, "approval_policy_denied")
        if digest(row["snapshot"]) != row["plan_hash"]:
            raise ApprovalError(409, "approval_plan_changed")
        decision = row["decision"] or {}
        if decision.get("decision") != "approve" or decision.get("plan_hash") != row["plan_hash"]:
            raise ApprovalError(409, "execution_requires_approval")
        state = await graph.aget_state(service.config(request_id))
        if state.next or state.values.get("status") != "approved_ready":
            raise ApprovalError(409, "approval_recovery_required")
        if service.cipher is None:
            raise ApprovalError(503, "execution_key_not_configured")
        if not row.get("execution_payload"):
            raise ApprovalError(409, "legacy_approval_resubmit_required")
        try:
            plan = service.cipher.open(row["execution_payload"], subject.tenant, request_id)
        except ValueError as exc:
            raise ApprovalError(409, "execution_payload_invalid") from exc
        if digest(plan.model_dump(mode="json", exclude_unset=True)) != row["snapshot"].get(
            "execution_plan_hash"
        ):
            raise ApprovalError(409, "execution_plan_changed")
        cursor = await conn.execute(
            "SELECT journal FROM execution_runs WHERE request_id=%s", (request_id,)
        )
        saved = await cursor.fetchone()
        journal = saved["journal"] if saved else None
        cursor = await conn.execute(
            "SELECT 1 FROM reconciliation_resolutions WHERE request_id=%s", (request_id,)
        )
        if await cursor.fetchone():
            raise ApprovalError(409, "reconciliation_already_closed")
        if journal is None and datetime.now(UTC) >= row["expires_at"]:
            raise ApprovalError(409, "execution_approval_expired")
        await self._issue_grant(conn, row, plan, subject)
        if hasattr(self.gateway, "bind"):
            self.gateway.bind(self.grant, plan, journal)
        return row, plan, journal

    async def run_prepared(self, conn, row, plan, journal, subject):
        """Drive a validated immutable plan while still holding its request lock."""
        request_id = row["id"]
        if journal and journal["status"] in {"compensating", "compensation_waiting"}:
            return await Saga(self).run(conn, plan, journal, subject)
        if journal and journal["status"] not in {"running", "retry_waiting"}:
            if (
                plan.saga_version == 1
                and "saga" not in journal
                and journal["status"]
                in {
                    "compensation_required",
                    "human_required",
                    "retry_exhausted",
                    "partial_success",
                }
            ):
                return await Saga(self).run(conn, plan, journal, subject)
            return journal
        if journal is None:
            journal = {
                "request_id": request_id,
                "plan_hash": row["plan_hash"],
                "status": "running",
                "steps": [
                    {
                        "step_id": step.id,
                        "operation": step.operation,
                        "status": "not_started",
                        "attempts": 0,
                        "events": [],
                    }
                    for step in plan.ordered_steps()
                ],
            }
        if hasattr(self.gateway, "bind"):
            self.gateway.bind(self.grant, plan, journal)
        result = await self.drive(conn, row, plan, journal, subject)
        if (
            (self.grant is None or self.grant.plan_version == 1)
            and plan.saga_version == 1
            and result["status"]
            not in {
                "succeeded",
                "running",
                "retry_waiting",
            }
        ):
            return await Saga(self).run(conn, plan, result, subject)
        return result

    async def save(self, conn, journal):
        if self.grant is not None and self.grant.plan_version == 2:
            from core.graph.stages import event

            async with conn.transaction():
                await self._save_journal(conn, journal)
                row = {"id": journal["request_id"], "tenant": self.grant.tenant}
                for entry in journal["steps"]:
                    if entry["step_id"] not in self.grant.steps or entry["status"] == "not_started":
                        continue
                    await event(
                        conn,
                        row,
                        "step:"
                        + entry["step_id"]
                        + ":"
                        + entry["status"]
                        + ":"
                        + str(entry["attempts"]),
                        entry["status"],
                        gate_id=self.grant.gate_id,
                        step_id=entry["step_id"],
                        operation=entry["operation"],
                        attempts=entry["attempts"],
                        outcome_unknown=entry.get("outcome_unknown", False),
                    )
            return
        await self._save_journal(conn, journal)

    async def _save_journal(self, conn, journal):
        await conn.execute(
            "INSERT INTO execution_runs(request_id,journal) VALUES (%s,%s) "
            "ON CONFLICT(request_id) DO UPDATE SET journal=EXCLUDED.journal,updated_at=now()",
            (journal["request_id"], Jsonb(journal)),
        )

    async def authorize(self, query):
        decision = await self.approvals.policy.authorize(query)
        if self.abort_on_policy_outage and decision.degraded:
            raise ApprovalError(503, "execution_policy_unavailable")
        return decision

    async def drive(self, conn, row, plan, journal, subject):
        from core.procurement.receipt_evidence import ambiguous

        results = {
            s["step_id"]: s["result"] for s in journal["steps"] if s["status"] == "succeeded"
        }
        for step, entry in zip(plan.ordered_steps(), journal["steps"], strict=True):
            if entry["status"] == "succeeded":
                continue
            park_unknown = is_allocation_bind(row, step.operation)
            if park_unknown and ambiguous(entry):
                entry["outcome_unknown"] = True
                return await self.stop(conn, journal, entry, "blocked", ALLOCATION_OUTCOME_UNKNOWN)
            if self.grant is not None and self.grant.plan_version == 2:
                if step.id not in self.grant.steps:
                    continue
                if not set(step.depends_on) <= set(results):
                    return await self.stop(
                        conn, journal, entry, "human_required", "stage_dependency_incomplete"
                    )
            try:
                args = {
                    k: results[v.step][v.field] if isinstance(v, Ref) else v
                    for k, v in step.arguments.items()
                }
                args = SCHEMAS[step.operation].model_validate(args).model_dump(mode="json")
            except (ValidationError, KeyError, TypeError):
                return await self.stop(
                    conn, journal, entry, "human_required", "invalid_tool_arguments"
                )
            key = idempotency_key(subject.tenant, row["id"], row["plan_hash"], step, args)
            if entry.get("key", key) != key:
                raise ApprovalError(409, "execution_arguments_changed")
            entry["key"] = key
            if (
                self.grant is not None
                and self.grant.plan_version == 2
                and entry.get("outcome_unknown")
            ):
                receipt = await self.gateway.receipt(step, key)
                if receipt.status == "succeeded":
                    entry.update(
                        status="succeeded", result={"id": receipt.result_id}, outcome_unknown=False
                    )
                    results[step.id] = entry["result"]
                    await self.save(conn, journal)
                    continue
                if receipt.code != "receipt_missing":
                    raise ApprovalError(503, "stage_receipt_unconfirmed")
            while entry["attempts"] < self.retry.max_attempts:
                if (
                    self.grant is not None
                    and self.grant.plan_version == 2
                    and entry.get("outcome_unknown")
                ):
                    receipt = await self.gateway.receipt(step, key)
                    if receipt.status == "succeeded":
                        entry.update(
                            status="succeeded",
                            result={"id": receipt.result_id},
                            outcome_unknown=False,
                        )
                        results[step.id] = entry["result"]
                        await self.save(conn, journal)
                        break
                    if receipt.code != "receipt_missing":
                        raise ApprovalError(503, "stage_receipt_unconfirmed")
                    entry["outcome_unknown"] = False
                if entry.get("next_attempt_at"):
                    remaining = (
                        datetime.fromisoformat(entry["next_attempt_at"]) - datetime.now(UTC)
                    ).total_seconds()
                    if remaining > self.retry.max_inline_delay:
                        journal["status"] = "retry_waiting"
                        await self.save(conn, journal)
                        return journal
                    if remaining > 0:
                        await asyncio.sleep(remaining)
                if self.identity_guard is not None:
                    self.identity_guard()
                await self.check_runtime(conn, subject)
                if self.step_guard is not None:
                    # 每步重新校验撤销规则：停用批准人/授权人后，下一步写入必须停止。
                    await self.step_guard(conn, step, args)
                self.assert_step_authorized(step)
                actions = [step.operation]
                if args.get("permission") == "admin":
                    actions.append("admin.grant")
                exec_subject, exec_ctx = self._step_auth(subject)
                for action in actions:
                    allowed = await self.authorize(
                        PolicyQuery(
                            subject=exec_subject,
                            action=action,
                            resource=PolicyResource(
                                type=step.operation.split(".")[0], id=args.get("repo_id")
                            ),
                            context=exec_ctx,
                        )
                    )
                    if not allowed.allow:
                        return await self.stop(
                            conn, journal, entry, "human_required", "execution_policy_denied"
                        )
                # Persist unknown outcome before sending: a crash can happen after remote commit.
                prior_unknown = entry.get("outcome_unknown", False)
                reserve_seat = not prior_unknown and is_allocation_bind(row, step.operation)
                # Supplier commits take the same stock lock. Release it before any I/O.
                try:
                    async with conn.transaction() if reserve_seat else nullcontext():
                        if reserve_seat:
                            from core.procurement.delivery import verify_assignments

                            await conn.execute(
                                "SELECT tenant FROM mockcorp_state WHERE tenant=%s FOR UPDATE",
                                (row["tenant"],),
                            )
                            await verify_assignments(conn, row)
                        entry.update(
                            status="running", attempts=entry["attempts"] + 1, outcome_unknown=True
                        )
                        entry.pop("next_attempt_at", None)
                        journal["status"] = "running"
                        event = {
                            "attempt": entry["attempts"],
                            "started_at": datetime.now(UTC).isoformat(),
                            "actor": subject.id,
                            "status": "started",
                        }
                        entry["events"].append(event)
                        await self.save(conn, journal)
                except ApprovalError as exc:
                    if not reserve_seat or exc.status != 409:
                        raise
                    return await self.stop(conn, journal, entry, "blocked", exc.detail)
                async with span(
                    "tool.call",
                    {"step_id": step.id, "operation": step.operation, "attempt": entry["attempts"]},
                ) as frame:
                    if row["snapshot"].get("lifecycle") and not prior_unknown:
                        probe = await self.gateway.call(step, args, key, dry_run=True)
                        result = (
                            await self.gateway.call(step, args, key)
                            if probe.status in {"previewed", "succeeded"}
                            else probe
                        )
                    else:
                        result = await self.gateway.call(step, args, key)
                    frame.output = {
                        "status": result.status,
                        "code": label(result.code),
                        "replayed": result.replayed,
                        "outcome_unknown": result.outcome_unknown,
                        "item_count": len(result.items or []),
                    }
                    frame.status = "ok" if result.status == "succeeded" else "error"
                entry["outcome_unknown"] = prior_unknown or result.outcome_unknown
                event.update(status=result.status, code=result.code, replayed=result.replayed)
                if result.items is not None:
                    entry["items"] = result.items
                if result.status == "partial_success":
                    entry["outcome_unknown"] = False
                    return await self.stop(
                        conn, journal, entry, "partial_success", "batch_partial_failure"
                    )
                if result.status == "succeeded":
                    entry.update(
                        status="succeeded", result={"id": result.result_id}, outcome_unknown=False
                    )
                    entry.pop("code", None)
                    results[step.id] = entry["result"]
                    await self.save(conn, journal)
                    break
                if park_unknown and entry["outcome_unknown"]:
                    return await self.stop(
                        conn, journal, entry, "blocked", ALLOCATION_OUTCOME_UNKNOWN
                    )
                if result.status != "retryable":
                    return await self.stop(conn, journal, entry, result.status, result.code)
                entry["code"] = result.code
                if entry["attempts"] < self.retry.max_attempts:
                    delay = self.retry.delay(entry["attempts"], result.retry_after)
                    event["delay_seconds"] = delay
                    entry.update(
                        status="retry_waiting",
                        next_attempt_at=(datetime.now(UTC) + timedelta(seconds=delay)).isoformat(),
                    )
                    await self.save(conn, journal)
            if entry["status"] != "succeeded":
                if (
                    self.grant is not None
                    and self.grant.plan_version == 2
                    and entry.get("outcome_unknown")
                ):
                    receipt = await self.gateway.receipt(step, key)
                    if receipt.status == "succeeded":
                        entry.update(
                            status="succeeded",
                            result={"id": receipt.result_id},
                            outcome_unknown=False,
                        )
                        results[step.id] = entry["result"]
                        await self.save(conn, journal)
                        continue
                    if receipt.code != "receipt_missing":
                        raise ApprovalError(503, "stage_receipt_unconfirmed")
                    entry["outcome_unknown"] = False
                return await self.stop(
                    conn,
                    journal,
                    entry,
                    "retry_exhausted",
                    entry.get("code", "interrupted_attempt_budget_exhausted"),
                )
        journal["status"] = (
            "succeeded"
            if all(s["status"] == "succeeded" for s in journal["steps"])
            else "stage_completed"
        )
        await self.save(conn, summarize(journal))
        return journal

    async def stop(self, conn, journal, entry, status, code):
        entry.update(status=status, code=code)
        journal.update(status=status, failed_step=entry["step_id"])
        journal["completed_steps"] = [
            s["step_id"] for s in journal["steps"] if s["status"] == "succeeded"
        ]
        journal["compensation_executed"] = False
        await self.save(conn, summarize(journal))
        return journal
