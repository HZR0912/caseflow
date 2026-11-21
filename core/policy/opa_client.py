"""OPA（Rego）策略客户端 —— 所有越权判断的唯一入口。

三条设计约束（也是面试会被追问的点）：

1. **fail-closed**：OPA 超时 / 5xx / 连不上 → 一律拒绝。策略引擎不可用时放行，
   等于把整个权限平面变成摆设。
2. **决策可解释**：调用 `/v1/data/caseflow/authz/decision` 拿 `{allow, reason}`，reason 进审计日志
   和前端提示，而不是只返回一个 false。
3. **不缓存决策**：角色可变、策略可热更新（OPA `--watch`），缓存会放大授权窗口。
"""

from __future__ import annotations

import time
from typing import Any, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, model_validator

from core.obs.privacy import label
from core.obs.runtime import headers, span

# 策略包路径：policies/authz.rego -> package caseflow.authz，对外契约是 decision 对象。
# 只查 decision 而不是整个包：内部规则（角色映射表等）不进入调用方视野。
DEFAULT_DECISION_PATH = "/v1/data/caseflow/authz/decision"

BUSINESS_ROLES = (
    "intern",
    "employee",
    "team_lead",
    "hr",
    "finance",
    "security_admin",
    "admin",
    "system_executor",
)


class PolicySubject(BaseModel):
    """发起动作的主体。role/roles/部门/额度均由服务端可信配置或组织表给出，不接受客户端自报。"""

    id: str
    role: str
    tenant: str = "default"
    roles: tuple[str, ...] = ()
    department_id: str | None = None
    managed_departments: tuple[str, ...] = ()
    capabilities: tuple[str, ...] = ()
    approval_limit_cents: int | None = Field(default=None, strict=True, ge=0)
    active: bool = True

    @property
    def all_roles(self) -> tuple[str, ...]:
        ordered: list[str] = []
        for item in (self.role, *self.roles):
            if item and item not in ordered:
                ordered.append(item)
        return tuple(ordered)

    def has_role(self, *candidates: str) -> bool:
        current = set(self.all_roles)
        return any(candidate in current for candidate in candidates)

    def to_opa_user(self) -> dict[str, Any]:
        user: dict[str, Any] = {
            "id": self.id,
            "role": self.role,
            "tenant": self.tenant,
        }
        if self.roles:
            user["roles"] = list(self.all_roles)
        if self.department_id is not None:
            user["department_id"] = self.department_id
        if self.managed_departments:
            user["managed_departments"] = list(self.managed_departments)
        if self.capabilities:
            user["capabilities"] = list(self.capabilities)
        if self.approval_limit_cents is not None:
            user["approval_limit_cents"] = self.approval_limit_cents
        if not self.active:
            user["active"] = False
        return user


class PolicyResource(BaseModel):
    """动作作用的对象。"""

    type: str
    id: str | None = None
    department_id: str | None = None
    owner_id: str | None = None


class PolicyContext(BaseModel):
    """OPA 决策的可信业务上下文：只能由服务端构造，禁止客户端直接透传。"""

    model_config = ConfigDict(strict=True, extra="forbid")

    plan_mode: bool | None = None
    intent: str | None = None
    business_type: str | None = None
    requester_id: str | None = None
    target_id: str | None = None
    requester_department: str | None = None
    target_department: str | None = None
    managed_departments: list[str] | None = None
    is_mentor_only: bool | None = None
    risk: Literal["low", "medium", "high"] | None = None
    amount_cents: int | None = Field(default=None, strict=True, ge=0)
    threshold_cents: int | None = Field(default=None, strict=True, ge=0)
    currency: str | None = None
    plan_hash: str | None = None
    policy_version: str | None = None
    prior_approvers: list[str] | None = None
    has_qualified_approver: bool | None = None
    effective_at: str | None = None
    service_grant: dict[str, Any] | None = None
    # 同关口幂等重放：同一签字人用同一 operation_id 重试，或在大决定已提交、
    # checkpoint 未推进时续跑。它与“跨关口换人重复签字”是两件事，必须区分。
    idempotent_replay: bool | None = None
    decided_by: str | None = None
    decision_operation_id: str | None = None
    requires_security: bool | None = None
    gate_id: str | None = None
    required_capabilities: list[str] | None = None
    candidate_eligible: bool | None = None
    inventory_system: Literal["identity", "code", "ticket", "money"] | None = None
    # Only the existing Saga/provider sets these after checking a successful
    # source effect. They distinguish legacy compensation from a new asset write.
    compensation_source_step_id: str | None = None
    compensation_source_key: str | None = None


class PolicyQuery(BaseModel):
    subject: PolicySubject
    action: str = Field(description="命名空间动作，如 code.invite_member / admin.grant")
    resource: PolicyResource
    context: PolicyContext | None = None

    def to_opa_input(self) -> dict[str, Any]:
        """转成 Rego 侧的 input 结构（保持与 policies/authz.rego 一致）。"""
        payload: dict[str, Any] = {
            "user": self.subject.to_opa_user(),
            "action": self.action,
            "resource": self.resource.model_dump(exclude_none=True),
        }
        if self.context is not None:
            ctx = self.context.model_dump(exclude_none=True)
            if ctx:
                payload["context"] = ctx
        return payload


class PolicyDecision(BaseModel):
    allow: bool
    reason: str
    disposition: Literal["deny", "auto", "require_approval"] = "deny"
    required_capabilities: list[str] = Field(default_factory=list)
    constraints: dict[str, Any] = Field(default_factory=dict)
    degraded: bool = Field(
        default=False, description="true 表示策略引擎不可用导致的兜底拒绝，需告警"
    )
    latency_ms: float = 0.0

    @classmethod
    def deny(cls, reason: str, *, degraded: bool, latency_ms: float = 0.0) -> PolicyDecision:
        return cls(
            allow=False,
            reason=reason,
            disposition="deny",
            degraded=degraded,
            latency_ms=latency_ms,
        )


class OPADecision(BaseModel):
    """OPA 的响应契约：禁止把字符串、数字等隐式转换为允许。"""

    model_config = ConfigDict(strict=True, extra="forbid")

    allow: bool
    reason: str = Field(min_length=1)
    disposition: Literal["deny", "auto", "require_approval"] | None = None
    required_capabilities: list[str] = Field(default_factory=list)
    constraints: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def consistent(self):
        # allow 与 disposition 必须自洽：拒绝却声称 auto、放行却声称 deny 都是契约错误，
        # 交给上层 fail-closed，而不是挑一个字段相信。
        if self.disposition == "deny" and self.allow:
            raise ValueError("disposition_contradicts_allow")
        if self.disposition in {"auto", "require_approval"} and not self.allow:
            raise ValueError("disposition_contradicts_allow")
        return self


class PolicyClient:
    """对 OPA HTTP API 的薄封装。故意不引入 OPA SDK：决策就是一次 POST。"""

    def __init__(
        self,
        base_url: str,
        *,
        timeout: float = 2.0,
        decision_path: str = DEFAULT_DECISION_PATH,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._decision_path = decision_path
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            base_url=base_url.rstrip("/"), timeout=timeout, trust_env=False
        )

    async def authorize(self, query: PolicyQuery) -> PolicyDecision:
        async with span("policy.authorize", {"action": label(query.action)}) as frame:
            result = await self._authorize(query)
            frame.output = {
                "allow": result.allow,
                "degraded": result.degraded,
                "reason": label(result.reason),
            }
            frame.status = "ok" if result.allow else "error"
            return result

    async def _authorize(self, query: PolicyQuery) -> PolicyDecision:
        started = time.perf_counter()
        try:
            response = await self._client.post(
                self._decision_path, json={"input": query.to_opa_input()}, headers=headers()
            )
            response.raise_for_status()
        except httpx.HTTPError as exc:  # 超时、连接失败、4xx/5xx 全部落到这里
            latency = (time.perf_counter() - started) * 1000
            return PolicyDecision.deny(
                f"policy_engine_unavailable:{type(exc).__name__}", degraded=True, latency_ms=latency
            )

        try:
            body = response.json()
            if not isinstance(body, dict):
                raise ValueError("OPA response must be an object")
            # OPA 对 undefined 决策省略 result；显式 null 或错误类型是契约故障。
            if "result" not in body:
                return PolicyDecision.deny(
                    "policy_undefined",
                    degraded=True,
                    latency_ms=(time.perf_counter() - started) * 1000,
                )
            result = OPADecision.model_validate(body["result"])
        except ValueError:  # 包括 JSONDecodeError 和 Pydantic ValidationError
            return PolicyDecision.deny(
                "policy_engine_invalid_response",
                degraded=True,
                latency_ms=(time.perf_counter() - started) * 1000,
            )

        return PolicyDecision(
            allow=result.allow,
            reason=result.reason,
            disposition=result.disposition or ("auto" if result.allow else "deny"),
            required_capabilities=result.required_capabilities,
            constraints=result.constraints,
            latency_ms=(time.perf_counter() - started) * 1000,
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()
