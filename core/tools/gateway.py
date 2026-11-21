"""Allowlisted MockCorp HTTP adapter and conservative failure classification."""

import math
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from urllib.parse import quote

import httpx
from apps.mockcorp.models import Identifier
from apps.mockcorp.preview import SCHEMAS
from pydantic import TypeAdapter

from core.obs.runtime import headers


@dataclass
class ToolResult:
    status: str
    code: str = ""
    result_id: str | None = None
    retry_after: float = 0
    outcome_unknown: bool = False
    replayed: bool = False
    items: list[dict] | None = None


BUSINESS_ERRORS = {
    "quote_invalid",
    "quote_signature_invalid",
    "quote_tenant_mismatch",
    "quote_catalog_changed",
    "quote_expired",
    "quote_total_mismatch",
    "quote_binding_mismatch",
    "quote_already_ordered",
    "supplier_admission_changed",
    "purchasable_inventory_insufficient",
    "purchased_seat_limit",
    "seat_already_bound",
    "order_already_refunded",
    "refund_exceeds_payment",
    "refund_window_manual_review_required",
    "activated_refund_manual_review_required",
    "domain_policy",
    "email_domain_denied",
    "duplicate_name",
    "seat_limit",
    "insufficient_funds",
    "mailboxes_already_exists",
    "users_already_exists",
    "active_mailbox_required",
    "code_seat_limit",
    "members_already_exists",
    "user_disabled",
}


def retry_after(value: str | None) -> float:
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        try:
            seconds = (parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds()
        except (TypeError, ValueError, OverflowError):
            return 0
    return max(0, seconds) if math.isfinite(seconds) else 0


def classify(response: httpx.Response, operation: str, arguments=None) -> ToolResult:
    try:
        body = response.json()
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {}
    error = body.get("error")
    code = error.get("code", "") if isinstance(error, dict) else ""
    if not isinstance(code, str):
        code = ""
    # Never persist arbitrary upstream text (it may contain PII or credentials).
    known = BUSINESS_ERRORS | {
        "expiry_grant_superseded_or_inactive",
        "expiry_member_instance_changed",
        "expiry_personnel_version_changed_replan_required",
        "role_change_template_changed",
        "personnel_receiver_acceptance_changed",
        "asset_restore_parent_out_of_scope",
        "asset_restore_parent_resource_missing",
        "asset_restore_parent_version_unproven",
        "asset_restore_parent_identity_unproven",
        "asset_restore_parent_instance_changed",
        "asset_restore_frozen_parent_version_unproven",
        "provider_asset_restore_binding_mismatch",
        "idempotency_key_conflict",
        "invalid_tool_arguments",
        "compensation_state_changed",
        "compensation_dependency_in_use",
        "compensation_source_mismatch",
        "compensation_unsupported",
    }
    safe_code = code if isinstance(code, str) and code in known else f"http_{response.status_code}"
    if operation == "ticket.assign_tickets" and response.status_code in {200, 207}:
        try:
            result = body["result"]
            items = result["items"]
            expected = arguments["ticket_ids"]
            ids = [item["id"] for item in items]
            succeeded = sum(item["status"] == "assigned" for item in items)
            if (
                body.get("operation") != operation
                or body.get("dry_run") is not False
                or len(ids) != len(set(ids))
                or set(ids) != set(expected)
                or any(item["status"] not in {"assigned", "failed"} for item in items)
                or type(result["succeeded"]) is not int
                or type(result["failed"]) is not int
                or result["succeeded"] != succeeded
                or result["failed"] != len(items) - succeeded
                or (response.status_code == 200 and result["failed"] != 0)
            ):
                raise ValueError("invalid_batch_receipt")
            return ToolResult(
                ("partial_success" if succeeded else "compensation_required")
                if result["failed"]
                else "succeeded",
                code="batch_all_failed" if not succeeded else "",
                items=[{"id": item["id"], "status": item["status"]} for item in items],
                replayed=response.headers.get("Idempotency-Replayed") == "true",
            )
        except (ValueError, KeyError, TypeError):
            return ToolResult("human_required", "invalid_batch_receipt", outcome_unknown=True)
    if code in BUSINESS_ERRORS:
        return ToolResult("compensation_required", safe_code)
    if response.status_code in {408, 429} or response.status_code >= 500:
        delay = retry_after(response.headers.get("Retry-After"))
        if delay > 86400:
            return ToolResult("human_required", "retry_after_too_large", outcome_unknown=True)
        return ToolResult(
            "retryable",
            safe_code,
            retry_after=delay,
            outcome_unknown=response.status_code != 429,
        )
    if response.status_code == 409 and code != "idempotency_key_conflict":
        return ToolResult("compensation_required", safe_code)
    if response.status_code in {200, 201}:
        result = body.get("result")
        try:
            identifier = TypeAdapter(Identifier).validate_python(result["id"])
            if body.get("operation") != operation or body.get("dry_run") is not False:
                raise ValueError("invalid_receipt")
        except (ValueError, KeyError, TypeError):
            return ToolResult("human_required", "invalid_success_receipt", outcome_unknown=True)
        return ToolResult(
            "succeeded",
            result_id=identifier,
            replayed=response.headers.get("Idempotency-Replayed") == "true",
        )
    return ToolResult(
        "human_required", safe_code, outcome_unknown=200 <= response.status_code < 300
    )


class HttpToolGateway:
    """供应方 HTTP 适配器。

    P1 之后不再用个人 Bearer 直接调供应方写接口：`bearer` 必须是专用受限服务身份，
    并且每次调用都要带一份绑定到“租户 + 申请 + 计划 + 步骤 + 操作 + 参数摘要”的
    调用授权（`X-Caseflow-Call-Authorization`）。供应方独立校验签名与摘要，
    因此同一授权无法换用到另一目标或另一组参数。
    """

    def __init__(
        self,
        base_url: str,
        bearer: str,
        client=None,
        timeout=10,
        *,
        authorizer=None,
        tenant: str | None = None,
        request_id: str | None = None,
        plan_hash: str | None = None,
        policy_version: str = "caseflow.authz.v2",
        approved_by: str | None = None,
        allowed_operations: set[str] | None = None,
    ):
        self.base_url, self.bearer = base_url.rstrip("/"), bearer
        self.client, self.timeout = client, timeout
        self.authorizer = authorizer
        self.tenant = tenant
        self.request_id = request_id
        self.plan_hash = plan_hash
        self.policy_version = policy_version
        self.approved_by = approved_by
        self.allowed_operations = allowed_operations
        self.grant = None
        self.plan = None
        self.journal = None

    def bind(self, grant, plan, journal):
        self.grant, self.plan, self.journal = grant, plan, journal
        self.tenant, self.request_id, self.plan_hash = (
            grant.tenant,
            grant.request_id,
            grant.plan_hash,
        )
        self.policy_version, self.approved_by = grant.policy_version, grant.approved_by
        self.allowed_operations = set(grant.allowed_operations)

    def validate_bound_call(self, step, payload):
        from core.graph.contracts import Ref
        from core.tools.grant import GrantError, arguments_digest

        if self.grant is None or self.grant.is_expired():
            raise GrantError(403, "execution_grant_required_or_expired")
        approved = next((s for s in self.plan.steps if s.id == step.id), None)
        if approved is None or approved != step or step.operation not in self.allowed_operations:
            raise GrantError(403, "execution_grant_step_mismatch")
        from core.tools.payload import _plain

        scope = self.grant.steps.get(step.id) or {}
        if scope.get("operation") != step.operation or scope.get(
            "arguments_digest"
        ) != arguments_digest(step.operation, {k: _plain(v) for k, v in step.arguments.items()}):
            raise GrantError(403, "execution_grant_step_mismatch")
        results = {
            entry["step_id"]: entry["result"]
            for entry in (self.journal or {}).get("steps", [])
            if entry["status"] == "succeeded"
        }
        try:
            resolved = {
                k: results[v.step][v.field] if isinstance(v, Ref) else v
                for k, v in approved.arguments.items()
            }
            expected = SCHEMAS[step.operation].model_validate(resolved).model_dump(mode="json")
        except (KeyError, ValueError, TypeError) as exc:
            raise GrantError(403, "execution_grant_reference_invalid") from exc
        if arguments_digest(step.operation, expected) != arguments_digest(step.operation, payload):
            raise GrantError(403, "execution_grant_arguments_mismatch")

    def call_authorization(self, step, payload: dict, key: str) -> str | None:
        if self.authorizer is None:
            return None
        self.validate_bound_call(step, payload)
        return self.authorizer.issue(
            tenant=self.tenant or "",
            request_id=self.request_id or "",
            plan_hash=self.plan_hash or "",
            step_id=step.id,
            operation=step.operation,
            arguments=payload,
            policy_version=self.policy_version,
            approved_by=self.approved_by or "system",
            idempotency_key=key,
            parent_request_id=self.grant.request_id,
            expires_at=datetime.fromisoformat(self.grant.expires_at).timestamp(),
            gate_id=self.grant.gate_id,
            stage_id=self.grant.stage_id,
            plan_version=self.grant.plan_version,
            contract_digest=self.grant.contract_digest,
        )

    def _headers(self, key: str, step=None, payload=None) -> dict:
        headers_ = {"Authorization": self.bearer, "Idempotency-Key": key, **headers()}
        if step is not None and payload is not None:
            authorization = self.call_authorization(step, payload, key)
            if authorization:
                headers_["X-Caseflow-Call-Authorization"] = authorization
        return headers_

    async def call(self, step, arguments, key):
        payload = SCHEMAS[step.operation].model_validate(arguments).model_dump(mode="json")
        paths = {
            "identity.create_user": "/v1/identity/users",
            "identity.create_mailbox": "/v1/identity/mailboxes",
            "ticket.create_ticket": "/v1/ticket/tickets",
            "ticket.assign_tickets": "/v1/ticket/tickets/assign",
            "money.create_order": "/v1/money/orders",
            "money.bind_seat": "/v1/money/seats",
            "money.refund": "/v1/money/refunds",
        }
        body_for_authorization = dict(payload)
        if step.operation == "code.invite_member":
            path = "/v1/code/repos/" + quote(payload.pop("repo_id"), safe="") + "/members"
        else:
            path = paths[step.operation]
        request_headers = self._headers(key, step, body_for_authorization)

        async def send(client):
            try:
                response = await client.post(
                    self.base_url + path,
                    json=payload,
                    headers=request_headers,
                    timeout=self.timeout,
                    follow_redirects=False,
                )
            except httpx.TransportError:
                return ToolResult("retryable", "transport_error", outcome_unknown=True)
            return classify(response, step.operation, arguments)

        if self.client is not None:
            return await send(self.client)
        async with httpx.AsyncClient() as client:
            return await send(client)

    async def receipt(self, step, key):
        """Independent bounded read; never replay a write to discover its result."""
        from core.tools.grant import GrantError

        grant = self.grant
        if grant is None or grant.plan_version != 2 or step.id not in grant.steps:
            raise GrantError(403, "receipt_grant_required")
        body = {"key": key}
        token = self.authorizer.issue(
            tenant=grant.tenant,
            request_id=grant.request_id,
            plan_hash=grant.plan_hash,
            step_id=step.id,
            operation="execution.receipt",
            arguments=body,
            policy_version=grant.policy_version,
            approved_by=grant.approved_by,
            parent_request_id=grant.request_id,
            gate_id=grant.gate_id,
            stage_id=grant.stage_id,
            plan_version=2,
            contract_digest=grant.contract_digest,
        )

        async def send(client):
            try:
                response = await client.post(
                    self.base_url + "/v1/execution-receipts",
                    json=body,
                    headers={"Authorization": self.bearer, "X-Caseflow-Call-Authorization": token},
                    timeout=self.timeout,
                )
                response.raise_for_status()
                value = response.json()
                if value.get("status") == "missing":
                    return ToolResult("missing", "receipt_missing")
                if value.get("status") == "committed":
                    return ToolResult(
                        "succeeded",
                        result_id=TypeAdapter(Identifier).validate_python(value["result_id"]),
                        replayed=True,
                    )
            except (httpx.HTTPError, ValueError, KeyError, TypeError):
                pass
            return ToolResult("retryable", "receipt_unconfirmed", outcome_unknown=True)

        if self.client is not None:
            return await send(self.client)
        async with httpx.AsyncClient() as client:
            return await send(client)

    def compensation_headers(self, operation, source_key, key):
        body = {"operation": operation, "source_key": source_key}
        request_headers = self._headers(key)
        if self.authorizer is not None:
            from core.tools.compensation import UNDO_ACTIONS, compensation_key
            from core.tools.grant import GrantError

            entries = (self.journal or {}).get("steps", [])
            source = next((entry for entry in entries if entry.get("key") == source_key), None)
            if (
                self.grant is None
                or self.grant.is_expired()
                or source is None
                or source["status"] not in {"succeeded", "partial_success"}
                or source.get("outcome_unknown")
                or source["operation"] != operation
                or (self.grant.steps.get(source["step_id"]) or {}).get("operation") != operation
                or UNDO_ACTIONS.get(operation) not in self.allowed_operations
                or key != compensation_key(source_key)
                or not any(
                    item.get("source_key") == source_key
                    for item in self.journal.get("saga", {}).get("steps", [])
                )
            ):
                raise GrantError(403, "compensation_grant_source_mismatch")
            request_headers["X-Caseflow-Call-Authorization"] = self.authorizer.issue(
                tenant=self.grant.tenant,
                request_id=self.grant.request_id,
                plan_hash=self.grant.plan_hash,
                step_id=source["step_id"],
                operation="saga.compensate",
                arguments=body,
                policy_version=self.grant.policy_version,
                approved_by=self.grant.approved_by,
                idempotency_key=key,
                parent_request_id=self.grant.request_id,
                expires_at=datetime.fromisoformat(self.grant.expires_at).timestamp(),
            )
        return request_headers

    async def compensate(self, operation, source_key, key):
        body = {"operation": operation, "source_key": source_key}
        request_headers = self.compensation_headers(operation, source_key, key)

        async def send(client):
            try:
                response = await client.post(
                    self.base_url + "/v1/compensations",
                    json=body,
                    headers=request_headers,
                    timeout=self.timeout,
                    follow_redirects=False,
                )
            except httpx.TransportError:
                return ToolResult("retryable", "transport_error", outcome_unknown=True)
            return classify(response, "saga.compensate")

        if self.client is not None:
            return await send(self.client)
        async with httpx.AsyncClient() as client:
            return await send(client)
