"""Purpose-specific inventory read grants; never an execution/preview credential."""

import base64
import hashlib
import hmac
import time
from typing import Literal

from pydantic import Field

from core.assets.contracts import InventoryScope
from core.graph.contracts import StrictModel
from core.tools.grant import GrantError
from core.tools.preview_auth import canonical, digest

HEADER = "X-Caseflow-Inventory-Authorization"
TTL_SECONDS = 120


class InventoryGrant(StrictModel):
    purpose: Literal["inventory_read_v1"] = "inventory_read_v1"
    scope: InventoryScope
    page_size: int = Field(ge=1, le=100)
    issued_at: float = Field(allow_inf_nan=False)
    expires_at: float = Field(allow_inf_nan=False)
    delegation_id: str | None = None
    authority_id: str | None = None


class InventorySigner:
    def __init__(self, secret):
        self.secret = secret

    def key(self, purpose):
        if not self.secret:
            raise GrantError(503, "inventory_secret_not_configured")
        return hmac.digest(self.secret.encode(), purpose.encode(), "sha256")

    def seal(self, value, purpose):
        body = canonical(value)
        return (
            base64.urlsafe_b64encode(body).decode()
            + "."
            + hmac.new(self.key(purpose), body, hashlib.sha256).hexdigest()
        )

    def open(self, token, purpose):
        import json

        if not token:
            raise GrantError(403, "inventory_authorization_required")
        try:
            if len(token) > 262144:
                raise ValueError("oversize")
            value, signature = token.split(".")
            body = base64.b64decode(value, altchars=b"-_", validate=True)
            if not hmac.compare_digest(
                signature, hmac.new(self.key(purpose), body, hashlib.sha256).hexdigest()
            ):
                raise ValueError("signature")
            return json.loads(body)
        except (ValueError, TypeError) as exc:
            raise GrantError(403, "inventory_authorization_invalid") from exc

    def issue(self, scope, page_size, *, delegation_id=None, authority_id=None):
        now = time.time()
        return self.sign(
            InventoryGrant(
                scope=scope,
                page_size=page_size,
                issued_at=now,
                expires_at=now + TTL_SECONDS,
                delegation_id=delegation_id,
                authority_id=authority_id,
            )
        )

    def sign(self, grant):
        return self.seal(grant.model_dump(mode="json"), "inventory_read_v1")

    def verify(self, token, subject, request):
        try:
            grant = InventoryGrant.model_validate(self.open(token, "inventory_read_v1"))
        except ValueError as exc:
            raise GrantError(403, "inventory_authorization_invalid") from exc
        now = time.time()
        if not grant.issued_at <= now < grant.expires_at or not (
            0 < grant.expires_at - grant.issued_at <= TTL_SECONDS
        ):
            raise GrantError(403, "inventory_authorization_expired")
        if (
            grant.scope.tenant != subject.tenant
            or not (
                grant.scope.subject_digest == digest(subject.model_dump(mode="json"))
                if not grant.delegation_id
                else subject.role == "system_executor" and grant.authority_id
            )
            or grant.scope.person_id != request.person_id
            or grant.page_size != request.page_size
            or not grant.scope.systems[request.system].allowed
        ):
            raise GrantError(403, "inventory_authorization_binding_mismatch")
        return grant

    def cursor(self, grant, system, version, offset):
        return self.seal(
            dict(
                grant=digest(grant.model_dump(mode="json")),
                system=system,
                version=version,
                offset=offset,
            ),
            "inventory_cursor_v1",
        )

    def offset(self, token, grant, system, version):
        value = self.open(token, "inventory_cursor_v1")
        if (
            value.get("grant") != digest(grant.model_dump(mode="json"))
            or value.get("system") != system
            or value.get("version") != version
            or type(value.get("offset")) is not int
            or value["offset"] < 1
        ):
            raise GrantError(409, "inventory_cursor_or_version_changed")
        return value["offset"]
