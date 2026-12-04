"""Per-turn, authorized read tools and their source-verified procurement evidence."""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Annotated, Literal, TypedDict

import httpx
import psycopg
from fastapi import HTTPException, Request
from langchain_core.tools import StructuredTool
from psycopg_pool import PoolClosed, PoolTimeout, TooManyRequests
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from core.errors import ApprovalError
from core.policy.opa_client import PolicySubject
from core.rag.store import PolicyStoreUnavailable

if TYPE_CHECKING:
    from core.graph.approval_service import ApprovalService


READONLY_TOOL_NAMES = frozenset(
    {
        "search_policy",
        "read_catalog",
        "read_reusable_licenses",
        "read_budget_threshold",
        "read_authorized_people",
    }
)
_POLICY_SCOPE = frozenset({"procurement-seat"})
_POLICY_FIELDS = ("chunk_id", "version", "citation", "quote", "char_start", "char_end")
_CATALOG_FIELDS = ("item_id", "name", "currency", "unit_price_cents", "seats")


@dataclass(frozen=True, kw_only=True, slots=True)
class ReadonlyToolContext:
    request: Request
    subject: PolicySubject
    approvals: ApprovalService


@dataclass(frozen=True, slots=True, init=False)
class GroundedFact:
    tool_name: str
    fetched_at: str
    source_id: str
    canonical_args: str
    _payload_json: str

    def __init__(
        self, tool_name: str, fetched_at: str, source_id: str, canonical_args: str, payload: dict
    ) -> None:
        object.__setattr__(self, "tool_name", tool_name)
        object.__setattr__(self, "fetched_at", fetched_at)
        object.__setattr__(self, "source_id", source_id)
        object.__setattr__(self, "canonical_args", canonical_args)
        object.__setattr__(self, "_payload_json", _json(payload))

    @property
    def payload(self) -> dict:
        """Give callers a JSON-compatible copy without exposing stored evidence to mutation."""
        return json.loads(self._payload_json)


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _PolicyArgs(_Args):
    query: str = Field(min_length=1, max_length=200)
    as_of: str | None = Field(default=None, pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
    doc_keys: list[Annotated[str, Field(min_length=1, max_length=100)]] | None = Field(
        default=None, max_length=20
    )


class _QueryArgs(_Args):
    query: str = Field(default="", max_length=200)


class _LicenseArgs(_Args):
    item_id: str | None = Field(default=None, min_length=1, max_length=64)


class _ThresholdArgs(_Args):
    tenant: str | None = Field(default=None, description="Omit, or pass the current tenant only.")


_Status = Literal["found", "empty", "incomplete", "denied", "unavailable"]


class _Result(TypedDict):
    status: _Status
    items: list[dict]
    source_ids: list[str]


class _NoEvidence(Exception):
    def __init__(self, status: _Status, *, policy_gate: bool = False) -> None:
        self.status = status
        self.policy_gate = policy_gate


@dataclass(slots=True)
class _Flight:
    task: asyncio.Task[_Result]
    waiters: int = 0


def _json(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _search_key(value: str) -> str:
    return " ".join(value.casefold().split())


def _result(status: _Status) -> _Result:
    return {"status": status, "items": [], "source_ids": []}


class ReadonlyToolBundle:
    """Scope cached responses, authorization outcomes and evidence to a single turn."""

    def __init__(self, ctx: ReadonlyToolContext) -> None:
        self._ctx = ctx
        self._flights: dict[tuple[str, str], _Flight] = {}
        self.facts: list[GroundedFact] = []
        self.verified_chunks: dict[str, dict] = {}
        self.allowed_item_ids: set[str] = set()
        self.allowed_recipients: set[str] = set()
        self.opa_denials: list[dict] = []
        self.trace: list[dict] = []
        self.tool_call_count = 0
        self.backend_call_count = 0
        self.tools: list[StructuredTool] = [
            StructuredTool.from_function(
                name=name,
                coroutine=func,
                description=description,
                args_schema=schema,
            )
            for name, func, description, schema in (
                (
                    "search_policy",
                    self._search_policy,
                    "Return verified procurement policy excerpts, not the full document.",
                    _PolicyArgs,
                ),
                (
                    "read_catalog",
                    self._read_catalog,
                    "Read the supplier catalog by SKU or name. unit_price_cents is a reference "
                    "price, not a quote; seats is supplier catalog stock, not reusable seats.",
                    _QueryArgs,
                ),
                (
                    "read_reusable_licenses",
                    self._read_reusable_licenses,
                    "Read reusable seats by SKU in the current department. Incomplete means "
                    "availability is unknown, not zero.",
                    _LicenseArgs,
                ),
                (
                    "read_budget_threshold",
                    self._read_budget_threshold,
                    "Read the current tenant's procurement threshold in cents and its version.",
                    _ThresholdArgs,
                ),
                (
                    "read_authorized_people",
                    self._read_authorized_people,
                    "Look up a selectable person in the current department by exact ID or display "
                    "name. For the complete employee group, query department_employees.",
                    _QueryArgs,
                ),
            )
        ]

    @property
    def context(self) -> ReadonlyToolContext:
        """Trusted context for server-side orchestration, never a tool argument."""
        return self._ctx

    def tool_schemas(self) -> list[dict]:
        return [
            {
                "type": "function",
                "function": {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.args_schema.model_json_schema(),
                },
            }
            for tool in self.tools
        ]

    async def _cached(
        self, name: str, args: dict, loader: Callable[[], Awaitable[list[dict]]]
    ) -> _Result:
        self.tool_call_count += 1
        key = (name, _json(args))
        flight = self._flights.get(key)
        entry = {"tool_name": name, "deduplicated": flight is not None, "status": "unavailable"}
        self.trace.append(entry)
        if flight is None:
            flight = self._flights[key] = _Flight(asyncio.create_task(self._load(*key, loader)))
        flight.waiters += 1
        try:
            response = await asyncio.shield(flight.task)
            entry["status"] = response["status"]
            return deepcopy(response)
        finally:
            flight.waiters -= 1
            if flight.waiters == 0 and not flight.task.done():
                # Keep the shared read alive for other callers, but not after all have left.
                del self._flights[key]
                flight.task.cancel()

    async def _load(
        self, name: str, args: str, loader: Callable[[], Awaitable[list[dict]]]
    ) -> _Result:
        try:
            items = await loader()
        except _NoEvidence as exc:
            if exc.policy_gate:
                self.opa_denials.append({"tool_name": name, "status": exc.status})
            return _result(exc.status)
        except (ApprovalError, HTTPException) as exc:
            status = exc.status if isinstance(exc, ApprovalError) else exc.status_code
            return _result("denied" if status in {401, 403, 422} else "unavailable")
        except (
            PolicyStoreUnavailable,
            httpx.HTTPError,
            psycopg.Error,
            PoolClosed,
            PoolTimeout,
            TooManyRequests,
            TimeoutError,
            ValidationError,
            json.JSONDecodeError,
        ):
            return _result("unavailable")
        if not items:
            return _result("empty")

        timestamp = datetime.now(UTC).isoformat()
        facts = [
            GroundedFact(name, timestamp, f"src-{i}", args, row)
            for i, row in enumerate(items, start=len(self.facts) + 1)
        ]
        self.facts.extend(facts)
        if name == "search_policy":
            self.verified_chunks.update((fact.payload["chunk_id"], fact.payload) for fact in facts)
        elif name == "read_catalog":
            self.allowed_item_ids.update(row["item_id"] for row in items)
        elif name == "read_reusable_licenses":
            # A zero for a caller-supplied SKU is not proof that the SKU exists.
            self.allowed_item_ids.update(row["item_id"] for row in items if row["available"] > 0)
        elif name == "read_authorized_people":
            self.allowed_recipients.update(row["id"] for row in items)
        return {"status": "found", "items": items, "source_ids": [fact.source_id for fact in facts]}

    async def _require_policy_read(self) -> None:
        from apps.api.policies import policy_read_decision

        decision = await policy_read_decision(self._ctx.request, self._ctx.subject)
        if decision.degraded or not decision.allow:
            raise _NoEvidence("unavailable" if decision.degraded else "denied", policy_gate=True)

    async def _require_procurement(self) -> None:
        from apps.api.procurement_inquiries import authorize_procurement

        try:
            await authorize_procurement(self._ctx.approvals, self._ctx.subject)
        except ApprovalError as exc:
            if exc.detail in ("policy_unavailable", "assistant_business_scope_revoked"):
                raise _NoEvidence(
                    "unavailable" if exc.status == 503 else "denied", policy_gate=True
                ) from exc
            raise

    async def _search_policy(
        self, query: str, as_of: str | None = None, doc_keys: list[str] | None = None
    ) -> _Result:
        from apps.api.policies import ChunkRequest, chunk, verified_excerpts

        from core.assistant.queries import check_text

        # Keep the query text intact for the input guard and policy retriever.
        scope = sorted(_POLICY_SCOPE if doc_keys is None else _POLICY_SCOPE.intersection(doc_keys))

        async def load():
            if not query.strip():
                raise _NoEvidence("denied")
            check_text(query)
            await self._require_policy_read()
            if not scope:
                return []
            if as_of is not None:
                try:
                    day = date.fromisoformat(as_of)
                    if day.isoformat() != as_of:
                        raise ValueError
                except ValueError as exc:
                    raise _NoEvidence("denied") from exc
            request, subject = self._ctx.request, self._ctx.subject
            self.backend_call_count += 1
            if as_of is None:
                return await verified_excerpts(query, subject, request=request, doc_keys=scope)
            store = getattr(request.app.state, "policy_store", None)
            if store is None:
                raise _NoEvidence("unavailable")
            ranked = await store.search(
                query, top_k=3, as_of=day, include_superseded=False, doc_keys=scope
            )
            excerpts = []
            for hit in ranked.hits:
                checked = await chunk(ChunkRequest(chunk_id=hit.chunk_id, quote=hit.text), subject)
                start, end = hit.char_start, hit.char_end
                source = (
                    checked["doc_key"],
                    checked["version"],
                    checked["char_start"],
                    checked["char_end"],
                )
                if (
                    source != (hit.doc_key, hit.version, start, end)
                    or hit.doc_key not in scope
                    or not 0 <= start < end <= len(checked["body"])
                    or checked["body"][start:end] != hit.text
                ):
                    raise _NoEvidence("unavailable")
                excerpts.append({key: checked[key] for key in _POLICY_FIELDS})
            return excerpts

        return await self._cached(
            "search_policy", {"query": query, "as_of": as_of, "doc_keys": scope}, load
        )

    async def _read_catalog(self, query: str = "") -> _Result:
        normalized = _search_key(query)

        async def load():
            from core.assistant.procurement_conversation import authorized_catalog

            await self._require_procurement()
            self.backend_call_count += 1
            rows = await authorized_catalog(self._ctx.request, self._ctx.subject)
            return [
                {key: row[key] for key in _CATALOG_FIELDS}
                for row in rows
                if any(normalized in _search_key(row[key]) for key in ("item_id", "name"))
            ]

        return await self._cached("read_catalog", {"query": normalized}, load)

    async def _read_reusable_licenses(self, item_id: str | None = None) -> _Result:
        item_id = item_id.strip() if item_id is not None else None

        async def load():
            from apps.api.procurement import read_available_licenses

            from core.memory.organization import ensure_active_member

            if item_id == "":
                raise _NoEvidence("denied")
            # The shared inventory reader's require() collapses degraded OPA into 403.
            await self._require_procurement()
            subject, approvals = self._ctx.subject, self._ctx.approvals
            self.backend_call_count += 1
            rows, complete = await read_available_licenses(subject, approvals, item_id=item_id)
            if not complete:
                raise _NoEvidence("incomplete")
            async with approvals.connection() as conn:
                member = await ensure_active_member(conn, subject)
            if not member:
                raise _NoEvidence("denied")
            department_id = member["department_id"]
            counts: Counter[str] = Counter()
            if item_id is not None:
                counts[item_id] = 0
            for row in rows:
                sku = row["item_id"]
                if row["department_id"] == department_id and (item_id is None or sku == item_id):
                    counts[sku] += row["available"]
            return [
                {"department_id": department_id, "item_id": sku, "available": count}
                for sku, count in sorted(counts.items())
            ]

        return await self._cached("read_reusable_licenses", {"item_id": item_id}, load)

    async def _read_budget_threshold(self, tenant: str | None = None) -> _Result:
        from core.procurement.policy import current_threshold

        subject_tenant = self._ctx.subject.tenant
        requested = subject_tenant if tenant is None else tenant

        async def load():
            if requested != subject_tenant:
                raise _NoEvidence("denied")
            await self._require_policy_read()
            self.backend_call_count += 1
            async with self._ctx.approvals.connection() as conn:
                cents, version = await current_threshold(conn, subject_tenant)
            return [{"threshold_cents": cents, "policy_version": version}]

        return await self._cached("read_budget_threshold", {"tenant": requested}, load)

    async def _read_authorized_people(self, query: str = "") -> _Result:
        normalized = _search_key(query)

        async def load():
            from apps.api.procurement import procurement_chat_directory

            from core.assistant.procurement_dialogue import is_department_roster_answer

            await self._require_procurement()
            self.backend_call_count += 1
            directory = await procurement_chat_directory(self._ctx.subject, self._ctx.approvals)
            if not normalized:
                return []
            department = directory["department_id"]
            people = {
                row["id"]: {"id": row["id"], "display_name": row.get("display_name")}
                for row in directory["items"]
                if department is not None and row["department_id"] == department
            }
            if normalized in {
                "department_employees",
                "本部门员工",
                "本部门普通员工",
                "我们部门的员工",
            } or is_department_roster_answer(normalized):
                group = directory["department_employee_ids"]
                if (
                    group is None
                    or len(set(group)) != len(group)
                    or not set(group) <= people.keys()
                ):
                    raise _NoEvidence("incomplete")
                return [people[actor] for actor in group]
            return [
                row
                for row in people.values()
                if normalized in {_search_key(row["id"]), _search_key(row["display_name"] or "")}
            ]

        return await self._cached("read_authorized_people", {"query": normalized}, load)
