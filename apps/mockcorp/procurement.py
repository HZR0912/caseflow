"""P7 supplier-side catalog, signed quotes and append-only ledger.

Prices exist only here. CaseFlow must ask for a quote; it may never invent a
unit price. Quotes are HMAC-signed so the consumer can be handed an opaque token
without being trusted to keep the number intact.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from datetime import UTC, datetime
from uuid import uuid4

from pydantic import Field

from apps.mockcorp.models import Identifier, Input

QUOTE_PURPOSE = "mockcorp_quote_v1"
QUOTE_TTL_SECONDS = 900

FIXED_TERM = {
    "term_days": 365,
    "billing_model": "fixed_term_prepaid",
    "renewal": "disabled",
    "next_charge_cents": 0,
}

# Deliberately small, seeded catalog. `seats` is the remaining purchasable seat
# count; a quote is not a reservation, so the real check happens at order time.
CATALOG = {
    "code-seat": {
        **FIXED_TERM,
        "name": "代码托管席位",
        "vendor": "MockCorp Code",
        "unit_price_cents": 120000,
        "seats": 40,
    },
    "design-seat": {
        **FIXED_TERM,
        "name": "设计工具席位",
        "vendor": "MockCorp Design",
        "unit_price_cents": 259900,
        "seats": 10,
    },
    "ci-seat": {
        **FIXED_TERM,
        "name": "持续集成席位",
        "vendor": "MockCorp CI",
        "unit_price_cents": 5500,
        "seats": 200,
    },
    "observability-seat": {
        **FIXED_TERM,
        "name": "可观测性席位",
        "vendor": "MockCorp Ops",
        "unit_price_cents": 75000,
        "seats": 50,
    },
    "sandbox-seat": {
        **FIXED_TERM,
        "name": "沙箱环境席位",
        "vendor": "MockCorp Sandbox",
        "unit_price_cents": 499900,
        "seats": 5,
    },
}

# Supplier-controlled admission registry; catalog prices never imply admission.
SUPPLIERS = {item["vendor"]: "approved" for item in CATALOG.values()}


def require_admission(item_id):
    if SUPPLIERS.get(CATALOG[item_id]["vendor"]) != "approved":
        raise ValueError("supplier_admission_changed")


class CatalogItem(Input):
    item_id: Identifier | None = None


class QuoteRequest(Input):
    item_id: Identifier
    quantity: int = Field(strict=True, ge=1, le=1000)


class QuoteConfirmation(Input):
    quote: str = Field(min_length=1, max_length=8192)


def catalog() -> list[dict]:
    return [
        {"item_id": item_id, "currency": "CNY", **item} for item_id, item in sorted(CATALOG.items())
    ]


def item_version(item_id: str) -> str:
    return hashlib.sha256(
        json.dumps(CATALOG[item_id], sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()[:16]


def _key(secret: str) -> bytes:
    if not secret:
        raise ValueError("quote_secret_not_configured")
    return hmac.digest(secret.encode(), QUOTE_PURPOSE.encode(), "sha256")


def _body(payload: dict) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def issue_quote(secret: str, tenant: str, item_id: str, quantity: int) -> dict:
    item = CATALOG.get(item_id)
    if item is None:
        raise KeyError("catalog_item_unknown")
    require_admission(item_id)
    version = item_version(item_id)
    expires = int(time.time()) + QUOTE_TTL_SECONDS
    payload = {
        "purpose": QUOTE_PURPOSE,
        "quote_id": uuid4().hex,
        "tenant": tenant,
        "vendor": item["vendor"],
        "currency": "CNY",
        "item_id": item_id,
        "quantity": quantity,
        "unit_price_cents": item["unit_price_cents"],
        "total_cents": item["unit_price_cents"] * quantity,
        "subtotal_cents": item["unit_price_cents"] * quantity,
        "fees_cents": 0,
        "tax_cents": 0,
        "discount_cents": 0,
        "catalog_version": version,
        "expires_at": expires,
        **{key: item[key] for key in FIXED_TERM},
    }
    signature = hmac.new(_key(secret), _body(payload), hashlib.sha256).hexdigest()
    token = base64.urlsafe_b64encode(_body(payload)).decode() + "." + signature
    return {
        **payload,
        "vendor": item["vendor"],
        "name": item["name"],
        "currency": "CNY",
        "available_seats": item["seats"],
        "quote": token,
        "valid_until": datetime.fromtimestamp(expires, UTC).isoformat(),
    }


def verify_quote(secret: str, token: str, tenant: str) -> dict:
    """Recompute the signature and every bound field. Never trust the caller's copy."""
    if not token or len(token) > 8192:
        raise ValueError("quote_invalid")
    try:
        payload_b64, signature = token.split(".")
        body = base64.b64decode(payload_b64, altchars=b"-_", validate=True)
        payload = json.loads(body)
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        raise ValueError("quote_invalid") from exc
    expected = hmac.new(_key(secret), _body(payload), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, expected):
        raise ValueError("quote_signature_invalid")
    if payload.get("purpose") != QUOTE_PURPOSE:
        raise ValueError("quote_invalid")
    if payload.get("tenant") != tenant:
        raise ValueError("quote_tenant_mismatch")
    item_id = payload.get("item_id")
    if item_id not in CATALOG:
        raise ValueError("catalog_item_unknown")
    require_admission(item_id)
    if payload.get("catalog_version") != item_version(item_id):
        # The price list moved after the quote was issued: require a new quote.
        raise ValueError("quote_catalog_changed")
    if int(payload.get("expires_at", 0)) <= int(time.time()):
        raise ValueError("quote_expired")
    if payload.get("unit_price_cents") != CATALOG[item_id]["unit_price_cents"]:
        raise ValueError("quote_catalog_changed")
    if type(payload.get("quantity")) is not int or payload["quantity"] < 1:
        raise ValueError("quote_invalid")
    if payload.get("total_cents") != payload["unit_price_cents"] * payload["quantity"]:
        raise ValueError("quote_total_mismatch")
    return payload


def available_inventory(state: dict, item_id: str) -> int:
    """A quote is not a reservation. Purchases consume stock, refunds do not replenish it."""
    sold = sum(
        o["quantity"]
        for o in state.get("orders", {}).values()
        if o.get("item") == item_id and o.get("quote")
    )
    return max(0, CATALOG[item_id]["seats"] - sold)
