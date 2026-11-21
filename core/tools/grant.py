"""Provider-boundary call authorization.

The provider (MockCorp) must not accept personal employee credentials for writes.
It accepts only the dedicated service identity plus a short-lived, single-use
authorization that is HMAC-signed over the exact call:

    tenant | request_id | plan_hash | step_id | operation | arguments_digest
    | policy_version | approved_by | issued_at | expires_at | nonce

Because the digest covers the resolved arguments, the same authorization cannot be
reused for another target, another operation or different parameters. Because the
nonce is recorded, replaying the identical call is rejected as a duplicate delivery
(the caller must use the idempotency key path instead).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import time
from typing import Any

from pydantic import Field

from core.graph.contracts import StrictModel

PURPOSE = "provider_call_v1"


class ProviderCallAuthorization(StrictModel):
    purpose: str = PURPOSE
    tenant: str = Field(min_length=1)
    request_id: str = Field(min_length=1)
    plan_hash: str = Field(min_length=1)
    step_id: str = Field(min_length=1)
    operation: str = Field(min_length=1)
    arguments_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    policy_version: str = Field(min_length=1)
    approved_by: str = Field(min_length=1)
    issued_at: float
    expires_at: float
    nonce: str = Field(min_length=16, max_length=64)
    idempotency_key: str | None = None
    parent_request_id: str | None = None
    gate_id: str | None = None
    stage_id: str | None = None
    plan_version: int = 1
    contract_digest: str | None = None

    def canonical(self) -> str:
        return json.dumps(
            self.model_dump(mode="json", exclude={"purpose"}),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )


def arguments_digest(operation: str, arguments: dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(
            {"operation": operation, "arguments": arguments},
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode()
    ).hexdigest()


def sign(authorization: ProviderCallAuthorization, secret: str) -> str:
    """Return `<payload_b64>.<signature_hex>`; the payload is not secret, only bound."""
    import base64

    body = authorization.canonical().encode()
    signature = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(body).decode() + "." + signature


class GrantError(Exception):
    def __init__(self, status: int, detail: str):
        self.status, self.detail = status, detail
        super().__init__(detail)


class CallAuthorizer:
    """Mint (gateway side) and verify (provider side) call authorizations."""

    def __init__(self, secret: str, *, ttl_seconds: float = 120):
        # 空密钥不在构造期抛错：API 进程也会构造它，但只有真正签发/校验写调用时
        # 才需要密钥。缺失时 fail-closed（issue/verify 直接拒绝）。
        self.secret = secret
        self.ttl_seconds = ttl_seconds
        self._seen: dict[str, float] = {}

    def _require_secret(self) -> str:
        if not self.secret:
            raise GrantError(503, "provider_grant_secret_not_configured")
        return self.secret

    def issue(
        self,
        *,
        tenant: str,
        request_id: str,
        plan_hash: str,
        step_id: str,
        operation: str,
        arguments: dict[str, Any],
        policy_version: str,
        approved_by: str,
        idempotency_key: str | None = None,
        expires_at: float | None = None,
        parent_request_id: str | None = None,
        gate_id: str | None = None,
        stage_id: str | None = None,
        plan_version: int = 1,
        contract_digest: str | None = None,
    ) -> str:
        secret = self._require_secret()
        now = time.time()
        authorization = ProviderCallAuthorization(
            tenant=tenant,
            request_id=request_id,
            plan_hash=plan_hash,
            step_id=step_id,
            operation=operation,
            arguments_digest=arguments_digest(operation, arguments),
            policy_version=policy_version,
            approved_by=approved_by,
            issued_at=now,
            expires_at=min(now + self.ttl_seconds, expires_at)
            if expires_at
            else now + self.ttl_seconds,
            nonce=secrets.token_hex(16),
            idempotency_key=idempotency_key,
            parent_request_id=parent_request_id,
            gate_id=gate_id,
            stage_id=stage_id,
            plan_version=plan_version,
            contract_digest=contract_digest,
        )
        return sign(authorization, secret)

    def verify(
        self,
        token: str,
        *,
        tenant: str,
        operation: str,
        arguments: dict[str, Any],
        allowed_operations: set[str] | None = None,
        idempotency_key: str | None = None,
        now: float | None = None,
    ) -> ProviderCallAuthorization:
        import base64
        import binascii

        current = time.time() if now is None else now
        secret = self._require_secret()
        try:
            payload_b64, _, signature = token.partition(".")
            body = base64.urlsafe_b64decode(payload_b64.encode())
            expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
            if not hmac.compare_digest(expected, signature):
                raise GrantError(403, "call_authorization_signature_invalid")
            authorization = ProviderCallAuthorization.model_validate_json(body)
        except GrantError:
            raise
        except (ValueError, binascii.Error):
            raise GrantError(403, "call_authorization_invalid") from None
        if authorization.purpose != PURPOSE:
            raise GrantError(403, "call_authorization_invalid")
        if authorization.tenant != tenant:
            raise GrantError(403, "call_authorization_tenant_mismatch")
        if authorization.operation != operation:
            raise GrantError(403, "call_authorization_operation_mismatch")
        if (
            authorization.idempotency_key is not None
            and authorization.idempotency_key != idempotency_key
        ):
            raise GrantError(403, "call_authorization_key_mismatch")
        if authorization.arguments_digest != arguments_digest(operation, arguments):
            raise GrantError(403, "call_authorization_arguments_mismatch")
        if allowed_operations is not None and operation not in allowed_operations:
            raise GrantError(403, "call_authorization_operation_not_allowed")
        if current > authorization.expires_at:
            raise GrantError(403, "call_authorization_expired")
        if current < authorization.issued_at - 30:
            raise GrantError(403, "call_authorization_not_yet_valid")
        self._prune(current)
        if authorization.nonce in self._seen and authorization.idempotency_key is None:
            raise GrantError(409, "call_authorization_replayed")
        self._seen[authorization.nonce] = authorization.expires_at
        return authorization

    def _prune(self, now: float) -> None:
        if len(self._seen) < 4096:
            return
        self._seen = {k: v for k, v in self._seen.items() if v > now}
