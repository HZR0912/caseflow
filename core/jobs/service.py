"""Postgres owns consent and progress; Redis contains disposable wake-up IDs only."""

import hashlib
import json
import secrets
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta

from cryptography.fernet import InvalidToken

from core.graph.approval_service import ApprovalError
from core.memory.organization import ensure_active_member
from core.policy.opa_client import PolicySubject
from core.tools.execution import UNRESOLVED_OUTCOME, ExecutionService
from core.tools.gateway import HttpToolGateway
from core.tools.grant import CallAuthorizer

ACTIVE = {"queued", "running", "waiting"}
CONTINUABLE = {"running", "retry_waiting", "compensating", "compensation_waiting"}
PUBLIC_FIELDS = (
    "request_id",
    "status",
    "due_at",
    "actor",
    "authorized_at",
    "expires_at",
    "failures",
    "runs",
    "last_error",
    "updated_at",
)


class DeferredGateway:
    """延迟到真正发生远程调用时才要求服务身份/授权配置。

    审批被拒绝、已人工结案、无需继续等路径在 `prepare()` 阶段就会返回，
    不应因为“没配供应方服务身份”反而变成 503 掩盖真实业务结论。
    """

    def __init__(self, build):
        self._build = build
        self._gateway = None
        self._binding = None

    def bind(self, grant, plan, journal):
        self._binding = (grant, plan, journal)
        if self._gateway is not None and hasattr(self._gateway, "bind"):
            self._gateway.bind(grant, plan, journal)

    def _target(self):
        if self._gateway is None:
            self._gateway = self._build()
            if self._binding and hasattr(self._gateway, "bind"):
                self._gateway.bind(*self._binding)
        return self._gateway

    async def call(self, step, arguments, key, *, dry_run=False):
        if dry_run:
            return await self._target().call(step, arguments, key, dry_run=True)
        return await self._target().call(step, arguments, key)

    async def compensate(self, operation, source_key, key):
        return await self._target().compensate(operation, source_key, key)

    async def receipt(self, step, key):
        return await self._target().receipt(step, key)


class BackgroundJobs:
    def __init__(
        self,
        approvals,
        settings_provider,
        *,
        gateway_factory=None,
        retry=None,
        runtime=None,
        authorizer=None,
        service_identity=None,
        provider_client=None,
    ):
        self.approvals = approvals
        # Stage execution and procurement pre-flight receive the same worker
        # wiring, including the restricted supplier identity and client.
        # Keeping this back-reference here also covers embedded/test apps that
        # construct BackgroundJobs without the API lifespan helper.
        self.approvals.background_jobs = self
        self.settings_provider = settings_provider
        # None 表示走生产默认网关（受限服务身份 + 逐调用授权）；测试可注入替身网关。
        self.gateway_factory = gateway_factory
        self.retry = retry
        self.runtime = runtime
        # 供应方只接受专用受限服务身份 + 逐调用授权；个人 Bearer 只用于审计来源。
        self.authorizer = authorizer
        self.service_identity = service_identity
        self.provider_client = provider_client

    def subject_for(self, authorization):
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not token:
            raise ApprovalError(401, "background_credentials_revoked")
        digest = hashlib.sha256(token.encode()).hexdigest()
        for identity in self.settings_provider().auth_credentials:
            if secrets.compare_digest(digest, identity.token_sha256):
                if not identity.active:
                    raise ApprovalError(403, "background_credentials_revoked")
                return PolicySubject(
                    id=identity.user_id,
                    role=identity.role,
                    tenant=identity.tenant,
                    roles=tuple(identity.roles),
                    department_id=identity.department_id,
                    managed_departments=tuple(identity.managed_departments),
                    capabilities=tuple(identity.capabilities),
                    approval_limit_cents=identity.approval_limit_cents,
                    active=identity.active,
                )
        raise ApprovalError(401, "background_credentials_revoked")

    def guard(self, authorization, expected, expires_at):
        if datetime.now(UTC) >= expires_at:
            raise ApprovalError(403, "background_authorization_expired")
        if self.subject_for(authorization) != expected:
            raise ApprovalError(403, "background_identity_changed")

    def seal(self, authorization, subject, row, expires_at):
        # Use a purpose tag and all immutable bindings to prevent ciphertext substitution.
        payload = {
            "purpose": "background_execution_v1",
            "authorization": authorization,
            "subject": subject.model_dump(),
            "request_id": row["id"],
            "plan_hash": row["plan_hash"],
            "expires_at": expires_at.isoformat(),
        }
        return self.approvals.cipher.fernet.encrypt(json.dumps(payload).encode()).decode()

    def unseal(self, job):
        try:
            if self.approvals.cipher is None or not job["credential"]:
                raise ValueError("missing_ciphertext")
            data = json.loads(self.approvals.cipher.fernet.decrypt(job["credential"].encode()))
            subject = PolicySubject.model_validate(data["subject"])
            if (
                data["purpose"] != "background_execution_v1"
                or data["request_id"] != job["request_id"]
                or data["plan_hash"] != job["plan_hash"]
                or subject.id != job["actor"]
                or subject.tenant != job["tenant"]
                or subject.role != job["role"]
                or datetime.fromisoformat(data["expires_at"]) != job["expires_at"]
            ):
                raise ValueError("binding_mismatch")
            return data["authorization"], subject
        except (InvalidToken, ValueError, KeyError, TypeError) as exc:
            raise ApprovalError(403, "background_credential_invalid") from exc

    def service_bearer(self) -> str:
        """供应方只认专用服务身份；个人 Bearer 不再直接传递给供应方。"""
        identity = (
            self.service_identity
            or self.settings_provider().provider_service_identity.get_secret_value()
        )
        if not identity:
            raise ApprovalError(503, "background_service_identity_not_configured")
        service = self.subject_for("Bearer " + identity)
        if service.role != "system_executor":
            raise ApprovalError(403, "provider_service_identity_invalid")
        return "Bearer " + identity

    def _executor_for_row(
        self, authorization, subject, conn, request_id, *, approved_by=None, expires_at=None
    ):
        return self._executor_for_session(
            subject,
            authorization,
            expires_at,
            request_id=request_id,
            approved_by=approved_by,
            guard_identity=True,
        )

    def _executor_for_session(
        self,
        subject,
        authorization,
        expires_at,
        *,
        request_id=None,
        approved_by=None,
        guard_identity=True,
        mcp_required=False,
    ):
        """构造使用受限服务身份 + 逐调用授权的执行器。

        - 供应方 Bearer 是专用服务身份（`service_bearer()`），不是申请人/审批人本人；
        - 个人授权只作为审计来源（`approved_by`），不会被提权成 admin；
        - `step_guard` 在每次远程调用前重查目录在职状态与批准人有效性。

        测试或特殊部署可以注入 `gateway_factory`；此时会包装它而不是另造一个网关，
        但仍要求它最终使用受限服务身份。
        """
        settings = self.settings_provider()

        def build():
            if self.gateway_factory is not None:
                # 测试/特殊部署注入的网关：由注入方负责其身份语义，不再叠加服务身份。
                return self.gateway_factory(settings, authorization)
            if settings.mockcorp_transport == "mcp_stdio" or mcp_required:
                from core.tools.mcp_gateway import McpToolGateway

                return McpToolGateway(
                    settings,
                    self.service_bearer(),
                    settings_provider=self.settings_provider,
                    authorizer=self.authorizer
                    or CallAuthorizer(settings.provider_grant_secret.get_secret_value()),
                    tenant=subject.tenant,
                    request_id=request_id,
                    approved_by=approved_by or subject.id,
                )
            return HttpToolGateway(
                settings.mockcorp_url,
                self.service_bearer(),
                self.provider_client,
                authorizer=self.authorizer
                or CallAuthorizer(settings.provider_grant_secret.get_secret_value()),
                tenant=subject.tenant,
                request_id=request_id,
                approved_by=approved_by or subject.id,
            )

        gateway = DeferredGateway(build)
        return ExecutionService(
            self.approvals,
            gateway,
            self.retry,
            # Worker 与手动执行均逐步复核当前身份；OPA 故障作为可退避故障。
            identity_guard=self._execution_guard(
                authorization, subject, expires_at, guard_identity
            ),
            abort_on_policy_outage=True,
            authorization_expires_at=expires_at,
        )

    def _execution_guard(self, authorization, subject, expires_at, guard_identity: bool):
        """逐步执行前的身份守卫。

        - 手动执行（`execute()`）：完整校验凭据仍存在、未撤权、未过期；
        - 后台续跑（`run()`）：使用原到期时间，逐步校验当前凭据与身份。
        """

        def guard():
            if expires_at is not None:
                self._guard_expiry(subject, expires_at)
            if guard_identity:
                self.guard(authorization, subject, expires_at)

        return guard

    def _guard_expiry(self, subject, expires_at):
        if datetime.now(UTC) >= expires_at:
            raise ApprovalError(403, "background_authorization_expired")

    async def execute(self, request_id, subject, authorization):
        """Record fresh consent under the same lock before the first external effect."""
        async with self.approvals.session(request_id) as (conn, graph):
            settings = self.settings_provider()
            expires_at = datetime.now(UTC) + timedelta(
                hours=settings.background_authorization_hours
            )
            self.guard(authorization, subject, expires_at)
            await ensure_active_member(conn, subject)
            row = await self.approvals.row(conn, request_id, subject)
            if row.get("workflow_version") == 2:
                raise ApprovalError(409, "stage_workflow_runs_automatically")
            executor = self._executor_for_session(
                subject,
                authorization,
                expires_at,
                request_id=request_id,
            )
            async with conn.transaction():
                prepared = await executor.prepare(conn, graph, request_id, subject)
                row, plan, journal = prepared
                if executor.grant.authorized_by != subject.id:
                    raise ApprovalError(403, "execution_authorizer_mismatch")
                if not executor.can_continue(plan, journal):
                    await self.finish(conn, request_id, journal)
                    return journal
                expires_at = min(expires_at, datetime.fromisoformat(executor.grant.expires_at))
                previous = await (
                    await conn.execute(
                        "SELECT * FROM background_jobs WHERE request_id=%s", (request_id,)
                    )
                ).fetchone()
                if previous:
                    expires_at = min(expires_at, previous["expires_at"])
                    if previous["credential"]:
                        self.unseal(previous)
                credential = self.seal(authorization, subject, row, expires_at)
                # The queued job row and its audit entry commit together; a worker must never
                # be able to pick up a job whose start is not on the audit chain.
                async with conn.transaction():
                    await conn.execute(
                        "INSERT INTO background_jobs "
                        "(request_id,tenant,actor,role,plan_hash,credential,"
                        "authorized_at,expires_at,status) "
                        "VALUES (%s,%s,%s,%s,%s,%s,now(),%s,'queued') "
                        "ON CONFLICT(request_id) DO UPDATE SET "
                        "credential=EXCLUDED.credential,expires_at=EXCLUDED.expires_at,"
                        "status='queued',due_at=now(),failures=0,last_error=NULL,updated_at=now()",
                        (
                            request_id,
                            subject.tenant,
                            subject.id,
                            subject.role,
                            row["plan_hash"],
                            credential,
                            expires_at,
                        ),
                    )
                    await self.approvals.audit.append(
                        conn,
                        subject.tenant,
                        f"user:{subject.id}",
                        "execution.start",
                        {
                            "plan_hash": row["plan_hash"],
                            "steps": len(plan.ordered_steps()),
                        },
                        request_id=request_id,
                    )
            try:
                result = await executor.run_prepared(conn, *prepared, subject)
                await self.finish(conn, request_id, result)
                return result
            except ApprovalError as exc:
                await self.failed(conn, request_id, exc)
                raise

    async def get(self, request_id, subject):
        async with self.approvals.session() as (conn, _):
            row = await self.approvals.row(conn, request_id, subject)
            await self.approvals.readable(row, subject)
            cursor = await conn.execute(
                "SELECT * FROM background_jobs WHERE request_id=%s AND tenant=%s",
                (request_id, subject.tenant),
            )
            job = await cursor.fetchone()
            return {"job": {key: job[key] for key in PUBLIC_FIELDS} if job else None}

    async def due(self, limit=100):
        from core.access_lifecycle import expiry, personnel

        await expiry.scan(self)
        personnel_ids = await personnel.due(self.approvals, limit=min(limit, 50))
        async with self.approvals.connection() as conn:
            cursor = await conn.execute(
                "SELECT j.request_id FROM background_jobs j JOIN approval_requests a "
                "ON a.id=j.request_id LEFT JOIN execution_runs r ON r.request_id=j.request_id "
                "WHERE (j.status IN ('queued','running','waiting') AND j.due_at<=now()) OR "
                f"({UNRESOLVED_OUTCOME}) ORDER BY j.due_at LIMIT %s",
                (limit,),
            )
            return [row["request_id"] for row in await cursor.fetchall()] + personnel_ids

    async def run(self, request_id):
        """Duplicate wake-ups compete for the existing nonblocking approval advisory lock."""
        if request_id.startswith("personnel:"):
            from core.access_lifecycle import personnel

            await personnel.run(self, request_id.removeprefix("personnel:"))
            return
        try:
            async with self.approvals.session(request_id) as (conn, graph):
                cursor = await conn.execute(
                    "SELECT * FROM background_jobs WHERE request_id=%s",
                    (request_id,),
                )
                job = await cursor.fetchone()
                if not job:
                    return
                row = await (
                    await conn.execute("SELECT * FROM approval_requests WHERE id=%s", (request_id,))
                ).fetchone()
                uncertain = (
                    await (
                        await conn.execute(
                            "SELECT 1 FROM background_jobs j JOIN approval_requests a "
                            "ON a.id=j.request_id JOIN execution_runs r "
                            "ON r.request_id=j.request_id "
                            f"WHERE j.request_id=%s AND ({UNRESOLVED_OUTCOME})",
                            (request_id,),
                        )
                    ).fetchone()
                    if row and row.get("workflow_version") == 2
                    else None
                )
                if (
                    job["status"] not in ACTIVE or job["due_at"] > datetime.now(UTC)
                ) and not uncertain:
                    if row and row["status"] == "succeeded":
                        from core.procurement.seat_refund_workflow import project_stop_execution

                        await project_stop_execution(self.approvals, conn, row)
                    return
                if row and row.get("workflow_version") == 2:
                    from core.graph import stages

                    await stages.run(self, conn, graph, row)
                    from core.access_lifecycle.personnel import project_execution

                    await project_execution(conn, row)
                    from core.procurement.seat_refund_workflow import project_stop_execution

                    await project_stop_execution(self.approvals, conn, row)
                    return
                try:
                    authorization, subject = self.unseal(job)
                    self.guard(authorization, subject, job["expires_at"])
                    persisted = await (
                        await conn.execute(
                            "SELECT 1 FROM execution_authorizations WHERE request_id=%s",
                            (request_id,),
                        )
                    ).fetchone()
                    if not persisted:
                        raise ApprovalError(409, "legacy_background_reauthorization_required")
                    executor = self._executor_for_row(
                        authorization, subject, conn, request_id, expires_at=job["expires_at"]
                    )
                    prepared = await executor.prepare(conn, graph, request_id, subject)
                    if prepared[0]["plan_hash"] != job["plan_hash"]:
                        raise ApprovalError(409, "background_plan_changed")
                    # 续跑沿用首次批准的授权条件：不因重启获得更长有效期或更广权限。
                    # due_at is a bounded rescan delay, not an execution lease. The request
                    # advisory lock remains the sole exclusion mechanism, even past this time.
                    await conn.execute(
                        "UPDATE background_jobs SET status='running',runs=runs+1,"
                        "due_at=now()+interval '30 seconds',updated_at=now() WHERE request_id=%s",
                        (request_id,),
                    )
                    owner = subject.model_copy(update={"id": prepared[0]["requester"]})
                    observation = (
                        self.runtime.operation(owner, "execution.background", request_id)
                        if self.runtime is not None
                        else nullcontext(None)
                    )
                    async with observation as frame:
                        result = await executor.run_prepared(conn, *prepared, subject)
                        if frame is not None:
                            frame.output = {"status": result["status"]}
                            frame.status = "ok" if result["status"] == "succeeded" else "error"
                    await self.finish(conn, request_id, result)
                except ApprovalError as exc:
                    await self.failed(conn, request_id, exc)
                except Exception as exc:
                    # No exception text: it may contain DSNs, headers or tool arguments.
                    if isinstance(exc, ApprovalError):
                        raise
                    await self.failed(conn, request_id, ApprovalError(503, "background_run_failed"))
        except ApprovalError as exc:
            if exc.detail not in {"approval_busy_retry", "approval_storage_unavailable"}:
                raise

    async def failed(self, conn, request_id, exc):
        cursor = await conn.execute(
            "SELECT failures FROM background_jobs WHERE request_id=%s",
            (request_id,),
        )
        row = await cursor.fetchone()
        if row is None:
            return
        failures = row["failures"] + 1
        transient = (
            exc.status == 503 and failures < self.settings_provider().background_max_failures
        )
        delay = min(300, 2 ** min(failures, 8))
        await conn.execute(
            "UPDATE background_jobs SET status=%s,failures=%s,last_error=%s,"
            "due_at=%s,credential=CASE WHEN %s THEN credential ELSE NULL END,updated_at=now() "
            "WHERE request_id=%s",
            (
                "waiting" if transient else "blocked",
                failures,
                exc.detail,
                datetime.now(UTC) + timedelta(seconds=delay),
                transient,
                request_id,
            ),
        )

    async def finish(self, conn, request_id, journal):
        continuing = journal["status"] in CONTINUABLE
        entries = (
            journal.get("saga", {}).get("steps", [])
            if journal["status"] in {"compensating", "compensation_waiting"}
            else journal["steps"]
        )
        deadlines = [
            datetime.fromisoformat(item["next_attempt_at"])
            for item in entries
            if item.get("next_attempt_at") and item["status"] != "succeeded"
        ]
        due = min(deadlines) if deadlines else datetime.now(UTC)
        manual = bool(journal.get("summary", {}).get("manual")) or journal["status"] not in {
            "succeeded",
            "compensated",
            "partial_success",
            *CONTINUABLE,
        }
        await conn.execute(
            "UPDATE background_jobs SET status=%s,due_at=%s,last_error=%s,"
            "credential=CASE WHEN %s THEN credential ELSE NULL END,updated_at=now() "
            "WHERE request_id=%s",
            (
                "waiting" if continuing else "blocked" if manual else "completed",
                due,
                None if continuing or not manual else "execution_requires_manual_resolution",
                continuing,
                request_id,
            ),
        )
