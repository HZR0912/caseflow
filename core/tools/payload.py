"""Encrypt executable plans separately from redacted approval/checkpoint data."""

import json
from dataclasses import dataclass
from datetime import UTC, datetime

from cryptography.fernet import Fernet, InvalidToken
from pydantic import Field

from core.graph.contracts import Plan, QuoteVersionBinding, ResourceVersionBinding, StrictModel
from core.policy.opa_client import PolicySubject
from core.tools.compensation import UNDO_ACTIONS


@dataclass
class PreparedApproval:
    snapshot: dict
    plan: Plan


def _plain(value):
    """Ref 之类的占位符在签发时没有具体值，按其结构稳定序列化即可。"""
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain(v) for v in value]
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if dataclass_is_ref(value):
        return {"step": value.step, "field": value.field}
    return value


def dataclass_is_ref(value) -> bool:
    return hasattr(value, "step") and hasattr(value, "field")


class ConstrainedExecutionGrant(StrictModel):
    """P1 受限服务执行授权契约：绑定租户、申请、计划哈希、动作白名单与有效期。

    `steps` 记录每个被批准步骤的 operation 与参数摘要，使网关无法把同一授权
    换用于另一目标或未批准参数；`step_digest()` 由执行器在每次远程调用前核对。
    """

    purpose: str = "constrained_execution_v1"
    tenant: str = Field(min_length=1)
    request_id: str = Field(min_length=1)
    plan_hash: str = Field(min_length=1)
    allowed_operations: list[str] = Field(min_length=1)
    steps: dict[str, dict] = Field(default_factory=dict)
    policy_version: str = "caseflow.authz.v2"
    approved_by: str = Field(min_length=1)
    authorized_by: str = Field(min_length=1)
    issued_at: str = Field(min_length=1)
    expires_at: str = Field(min_length=1)
    approval_subject: dict = Field(default_factory=dict)
    authorization_subject: dict = Field(default_factory=dict)
    plan_version: int = 1
    gate_id: str | None = None
    stage_id: str | None = None
    contract_digest: str | None = None
    resource_bindings: dict[str, ResourceVersionBinding] = Field(default_factory=dict)
    quote_bindings: dict[str, QuoteVersionBinding] = Field(default_factory=dict)

    @classmethod
    def issue(
        cls,
        *,
        tenant: str,
        request_id: str,
        plan_hash: str,
        plan: Plan,
        approved_by: str,
        authorized_by: str,
        expires_at: datetime,
        step_arguments: dict[str, dict] | None = None,
        approval_subject: dict | None = None,
        authorization_subject: dict | None = None,
    ) -> "ConstrainedExecutionGrant":
        from core.tools.grant import arguments_digest

        ops: list[str] = ["approval.execute", "execution.run", "recovery.authorize"]
        steps: dict[str, dict] = {}
        for step in plan.ordered_steps():
            if step.operation not in ops:
                ops.append(step.operation)
            if step.arguments.get("permission") == "admin" and "admin.grant" not in ops:
                ops.append("admin.grant")
            undo = UNDO_ACTIONS.get(step.operation)
            if undo and undo not in ops:
                ops.append(undo)
            resolved = (step_arguments or {}).get(step.id) or step.arguments
            steps[step.id] = {
                "operation": step.operation,
                "arguments_digest": arguments_digest(
                    step.operation,
                    {k: _plain(v) for k, v in resolved.items()},
                ),
            }
        return cls(
            tenant=tenant,
            request_id=request_id,
            plan_hash=plan_hash,
            allowed_operations=ops,
            steps=steps,
            approved_by=approved_by,
            authorized_by=authorized_by,
            issued_at=datetime.now(UTC).isoformat(),
            expires_at=expires_at.isoformat(),
            approval_subject=approval_subject or {},
            authorization_subject=authorization_subject or {},
        )

    def step_digest(self, step_id: str) -> str | None:
        return (self.steps.get(step_id) or {}).get("arguments_digest")

    def is_expired(self, now: datetime | None = None) -> bool:
        current = now or datetime.now(UTC)
        return current >= datetime.fromisoformat(self.expires_at)

    def to_service_subject(self) -> PolicySubject:
        return PolicySubject(
            id=f"svc:executor:{self.request_id[:8]}",
            role="system_executor",
            tenant=self.tenant,
            roles=("system_executor",),
            active=True,
        )

    def to_opa_grant(self) -> dict:
        result = {
            "tenant": self.tenant,
            "request_id": self.request_id,
            "plan_hash": self.plan_hash,
            "allowed_operations": list(self.allowed_operations),
            "policy_version": self.policy_version,
            "approved_by": self.approved_by,
            "authorized_by": self.authorized_by,
            # 交给 OPA 自校验：授权是否已过期、是否覆盖本步骤。
            "issued_at": self.issued_at,
            "expires_at": self.expires_at,
            "steps": {sid: dict(value) for sid, value in self.steps.items()},
            # Included for every version: OPA checks it against gate["quote_bindings"],
            # and a v1 grant legitimately carries an empty map.
            "quote_bindings": {
                k: v.model_dump(mode="json") for k, v in self.quote_bindings.items()
            },
        }
        if self.plan_version == 2:
            result.update(
                plan_version=2,
                gate_id=self.gate_id,
                stage_id=self.stage_id,
                contract_digest=self.contract_digest,
                resource_bindings={
                    k: v.model_dump(mode="json") for k, v in self.resource_bindings.items()
                },
            )
        return result


class PlanCipher:
    def __init__(self, key: str):
        self.fernet = Fernet(key.encode())

    def seal(self, plan: Plan, tenant: str, request_id: str) -> str:
        data = {"tenant": tenant, "request_id": request_id, "plan": plan.model_dump(mode="json")}
        return self.fernet.encrypt(json.dumps(data, ensure_ascii=False).encode()).decode()

    def open(self, token: str, tenant: str, request_id: str) -> Plan:
        try:
            data = json.loads(self.fernet.decrypt(token.encode()))
            if data["tenant"] != tenant or data["request_id"] != request_id:
                raise ValueError("payload_binding_mismatch")
            return Plan.model_validate(data["plan"])
        except (InvalidToken, ValueError, KeyError, TypeError) as exc:
            raise ValueError("execution_payload_invalid") from exc

    def seal_grant(self, grant: ConstrainedExecutionGrant) -> str:
        return self.fernet.encrypt(
            json.dumps(grant.model_dump(mode="json"), ensure_ascii=False).encode()
        ).decode()

    def open_grant(
        self, token: str, *, tenant: str, request_id: str, plan_hash: str
    ) -> ConstrainedExecutionGrant:
        try:
            data = json.loads(self.fernet.decrypt(token.encode()))
            grant = ConstrainedExecutionGrant.model_validate(data)
            if (
                grant.purpose not in {"constrained_execution_v1", "constrained_execution_v2"}
                or grant.tenant != tenant
                or grant.request_id != request_id
                or grant.plan_hash != plan_hash
            ):
                raise ValueError("grant_binding_mismatch")
            if datetime.now(UTC) >= datetime.fromisoformat(grant.expires_at):
                raise ValueError("grant_expired")
            return grant
        except (InvalidToken, ValueError, KeyError, TypeError) as exc:
            raise ValueError("execution_grant_invalid") from exc
