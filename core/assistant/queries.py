"""Read-only business facade. No gateway execution, arbitrary URLs or caller identity override."""

import json
from datetime import UTC, datetime, timedelta

from fastapi.encoders import jsonable_encoder
from pydantic import TypeAdapter

from core.access_lifecycle import personnel
from core.assets.service import InventoryService
from core.assistant import draft_history
from core.assistant.protocol import Query
from core.assistant.service import Conversations
from core.errors import ApprovalError
from core.graph.approval_service import digest
from core.graph.onboarding_p5 import visible_people
from core.guardrails.injection import RuleInjectionDetector
from core.guardrails.normalize import normalize
from core.memory.organization import ensure_active_member, managed_departments_for


def check_text(value):
    text = json.dumps(jsonable_encoder(value), ensure_ascii=False)
    Conversations.safe(text)
    if RuleInjectionDetector().check(normalize(text)).blocked:
        raise ApprovalError(422, "assistant_untrusted_instruction_blocked")


class ReadTools:
    def __init__(self, conversations, subject, sid, request, settings, inventory=None):
        self.conversations, self.service = conversations, conversations.approvals
        self.subject, self.sid, self.request, self.settings = subject, sid, request, settings
        self.inventory = inventory

    async def reauthorize(self, observations, progress=None):
        """Recheck saved evidence using original ACLs; never mint another quote on GET."""
        progress = progress if progress is not None else {}
        for index, saved in enumerate(observations):
            progress.update(observation_index=index, tool=None, stage="validate_observation")
            if saved["expires_at"] <= datetime.now(UTC).isoformat():
                raise ApprovalError(409, "assistant_evidence_expired")
            query = TypeAdapter(Query).validate_python(saved["query"])
            progress.update(tool=query.tool, stage="read_source")
            if query.tool == "personnel_context":
                from core.assistant.personnel_context import observe

                person = self.entity(query.ref, observations, "person")
                current = await observe(self, person, saved=saved["items"][0]["data"])
                if digest(jsonable_encoder([current])) != saved["version_digest"]:
                    raise ApprovalError(409, "assistant_evidence_changed")
                progress["completed_observations"] = index + 1
                continue
            if query.tool == "quote":
                await self.conversations.get(self.subject, self.sid)
                item = self.entity(query.ref, observations, "item")
                current = await self.supplier("catalog")
                if item not in [v.model_dump(mode="json") for v in current]:
                    raise ApprovalError(409, "assistant_catalog_changed")
                progress["completed_observations"] = index + 1
                continue
            current = await self.call(query, observations)
            progress["stage"] = "compare_source"
            if current["version_digest"] != saved["version_digest"]:
                raise ApprovalError(409, "assistant_evidence_changed")
            progress["completed_observations"] = index + 1

    async def people(self, business, keyword=""):
        self.people_complete = True
        if business == "onboarding":
            raw = (await visible_people(self.service, self.subject))["items"]
            return [
                {
                    k: r.get(k)
                    for k in (
                        "person_id",
                        "display_name",
                        "department_id",
                        "job_role",
                        "version",
                        "template_version",
                        "employment_start",
                        "employment_end",
                        "confirmed_by",
                        "confirmed_at",
                    )
                }
                for r in raw
            ]
        if business == "procurement":
            from apps.api.procurement import people

            raw = (await people(self.subject, self.service))["items"]
            return [
                {
                    "person_id": r["id"],
                    "department_id": r["department_id"],
                    "display_name": r.get("display_name"),
                }
                for r in raw
            ]
        async with self.service.connection() as conn:
            await ensure_active_member(conn, self.subject)
            departments = await managed_departments_for(conn, self.subject)
            rows = await (
                await conn.execute(
                    "SELECT m.id,m.department_id,h.display_name,h.job_role,h.version "
                    "FROM org_members m LEFT JOIN hr_personnel_records h "
                    "ON h.tenant=m.tenant AND h.person_id=m.id WHERE m.tenant=%s AND m.active "
                    "AND (m.id=%s OR m.department_id=ANY(%s)) "
                    "AND (%s='' OR position(lower(%s) in lower(m.id||' '||"
                    "COALESCE(h.display_name,'')))>0) ORDER BY m.id LIMIT 101",
                    (self.subject.tenant, self.subject.id, departments, keyword, keyword),
                )
            ).fetchall()
            self.people_complete = len(rows) <= 100
            result = []
            for row in rows:
                member = await personnel.target(conn, self.subject, row["id"])
                try:
                    await personnel.permit(
                        conn, self.service, self.subject, member, "personnel.request"
                    )
                except ApprovalError as exc:
                    if exc.status == 403:
                        continue
                    raise
                result.append(
                    {
                        "person_id": row["id"],
                        **{
                            k: row[k]
                            for k in ("department_id", "display_name", "job_role", "version")
                        },
                    }
                )
            return result

    @staticmethod
    def entity(ref, observations, kind):
        for observation in observations:
            if observation["expires_at"] <= datetime.now(UTC).isoformat():
                continue
            for item in observation["items"]:
                if item["ref"] == ref and item["kind"] == kind:
                    return item["data"]
        raise ApprovalError(422, "assistant_reference_unproven_or_expired")

    async def supplier(self, action, *args):
        from apps.api.procurement import get_supplier_access

        from core.procurement import supplier

        # Extra buyer admission before borrowing the restricted provider identity.
        await self.conversations.admit(self.subject, "procurement")
        async for access in get_supplier_access(self.request, self.settings, self.subject):
            values = await getattr(supplier, action)(
                access.client, access.base_url, access.bearer, *args
            )
        return values

    async def current_draft_quote(self, version, item_id, quantity):
        from core.assistant.procurement_draft import plan

        async with (
            self.service.session("assistant:" + self.sid, wait_for_lock=True) as (conn, _),
            conn.transaction(),
        ):
            row = await self.conversations.row(conn, self.subject, self.sid, lock=True)
            self.conversations.version(row, version)
            bound = self.conversations.on_connection(conn)
            await bound.admit(self.subject, "procurement")
            await bound.approvals.require(self.subject, "approval.create")
            branch = await draft_history.active_branch(conn, self.sid, version)
            turn = await (
                await conn.execute(
                    "SELECT content FROM assistant_turns WHERE session_id=%s "
                    "AND version BETWEEN %s AND %s ORDER BY version DESC LIMIT 1",
                    (self.sid, branch.version, version),
                )
            ).fetchone()
            latest = (
                self.conversations.open(self.subject, self.sid, turn["content"]) if turn else {}
            )
            if await draft_history.has_submission(conn, self.sid) or not latest.get(
                "requested_draft_quote"
            ):
                raise ApprovalError(409, "assistant_procurement_quote_requires_structured_draft")
            _, _, _, allocation = await plan(
                bound.approvals,
                self.subject,
                latest["requirement_state"],
                read_only=True,
            )
            if allocation["status"] != "ready" or not any(
                line["item_id"] == item_id and line["purchase"] == quantity
                for line in allocation["lines"]
            ):
                raise ApprovalError(409, "assistant_procurement_draft_or_inventory_changed")
            return await self.supplier("quote", item_id, quantity)

    async def call(self, query, observations, *, draft_quote_version=None):
        view = await self.conversations.get(self.subject, self.sid)
        business = view["business_type"]
        check_text(query.model_dump())
        tool = query.tool
        expires = datetime.now(UTC) + timedelta(minutes=5)
        complete, kind, items = True, tool, []
        if tool == "people":
            kind = "person"
            keyword = query.query.casefold().strip()
            rows = await self.people(business, keyword)
            items = [
                r
                for r in rows
                if not keyword
                or keyword in (str(r.get("display_name", "")) + " " + r["person_id"]).casefold()
            ]
            complete = self.people_complete
        elif tool == "personnel_context":
            if business not in {"offboarding", "role_change"}:
                raise ApprovalError(422, "assistant_candidate_business_mismatch")
            from core.assistant.personnel_context import observe

            person = self.entity(query.ref, observations, "person")
            kind = "personnel_context"
            items = [await observe(self, person)]
        elif tool == "templates":
            person = self.entity(query.ref, observations, "person")
            # Templates are the actual P5 authorized directory projection, not an org-wide dump.
            rows = (await visible_people(self.service, self.subject))["items"]
            rows = [r for r in rows if r["person_id"] == person["person_id"]]
            if not rows:
                raise ApprovalError(403, "assistant_template_out_of_scope")
            rows = [r for r in rows if r.get("template_version") is not None]
            complete = bool(rows)
            kind = "template"
            items = [
                {
                    k: r.get(k)
                    for k in (
                        "person_id",
                        "job_role",
                        "department_id",
                        "repo_id",
                        "project_id",
                        "permission",
                        "template_version",
                    )
                }
                for r in rows
            ]
        elif tool == "policies":
            from apps.api.policies import require_policy_read, verified_excerpts

            await require_policy_read(self.request, self.subject)
            items = await verified_excerpts(query.query, self.subject, request=self.request)
            kind = "policy"
        elif tool == "catalog":
            values = await self.supplier("catalog")
            kind = "item"
            items = [
                v.model_dump(mode="json")
                for v in values
                if not query.query
                or query.query.casefold() in (v.name + " " + v.item_id).casefold()
            ]
        elif tool in ("licenses", "quote"):
            item = self.entity(query.ref, observations, "item")
            # Re-resolve the offered product now; old entity handles never grant authorization.
            current = await self.supplier("catalog")
            if item not in [v.model_dump(mode="json") for v in current]:
                raise ApprovalError(409, "assistant_catalog_changed")
            if tool == "licenses":
                from apps.api.procurement import available_licenses

                raw = await available_licenses(self.subject, self.service)
                kind = "license"
                items = [r for r in raw["items"] if r["item_id"] == item["item_id"]]
            else:
                if draft_quote_version is not None:
                    value = await self.current_draft_quote(
                        draft_quote_version, item["item_id"], query.quantity
                    )
                elif business == "procurement" and view.get("requirement_state", {}).get("intent"):
                    raise ApprovalError(
                        409, "assistant_procurement_quote_requires_structured_draft"
                    )
                else:
                    value = await self.supplier("quote", item["item_id"], query.quantity)
                if value.tenant != self.subject.tenant:
                    raise ApprovalError(403, "assistant_quote_tenant_mismatch")
                if (
                    value.quantity != query.quantity
                    or value.item_id != item["item_id"]
                    or value.currency != item["currency"]
                ):
                    raise ApprovalError(409, "procurement_quote_binding_mismatch")
                kind = "quote"
                items = [value.model_dump(mode="json", exclude={"quote", "tenant"})]
                expires = min(expires, datetime.fromtimestamp(value.expires_at, UTC))
        elif tool == "assets":
            person = self.entity(query.ref, observations, "person")
            inventory = InventoryService(
                self.service,
                self.settings.provider_grant_secret.get_secret_value(),
                self.settings.mockcorp_url,
            )
            value = await inventory.latest(self.subject, person["person_id"])
            kind = "asset_summary"
            if value:
                data = value.model_dump(mode="json")
                items = [
                    {
                        "person_id": person["person_id"],
                        "snapshot_id": data["id"],
                        "updated_at": data.get("updated_at"),
                        "systems": {
                            key: {k: v.get(k) for k in ("status", "complete", "unknown_reasons")}
                            for key, v in data["systems"].items()
                        },
                    }
                ]
            else:
                complete = False  # Missing inventory never becomes a zero-assets claim.
        elif tool == "requests":
            kind = "request"
            approvals = await self.service.list(self.subject)
            coordination = (await personnel.list_requests(self.service, self.subject))["items"]
            items = [
                {"request_id": r["id"], "request_kind": k, "status": r["status"]}
                for k, rows in (("approval", approvals), ("personnel", coordination))
                for r in rows
                if not query.query or query.query in r["id"]
            ]
            complete = len(approvals) < 100 and len(coordination) < 200
        elif tool in ("request_status", "receipts"):
            entity = self.entity(query.ref, observations, "request")
            result = (
                await self.service.get(entity["request_id"], self.subject)
                if entity["request_kind"] == "approval"
                else await personnel.get(self.service, self.subject, entity["request_id"])
            )
            kind = "request_status"
            items = [{**entity, "status": result["status"]}]
            if tool == "receipts":
                kind = "receipt_status"
                execution = result.get("execution") or {}
                if entity["request_kind"] == "personnel" and execution.get("id"):
                    execution = (await self.service.get(execution["id"], self.subject)).get(
                        "execution"
                    ) or {}
                items = [
                    {
                        "request_id": entity["request_id"],
                        **{
                            k: s.get(k)
                            for k in ("step_id", "status", "outcome_unknown", "replayed")
                        },
                    }
                    for s in execution.get("steps", [])
                ]
                complete = bool(execution)
        else:
            raise ApprovalError(422, "assistant_tool_not_allowlisted")
        encoded = jsonable_encoder(items[:40])
        check_text(encoded)
        # Redact prose, keep typed authorization IDs stable. No bearer or signed token is projected.
        for item in encoded:
            for field in ("display_name", "name", "vendor", "quote", "citation"):
                if field in item and isinstance(item[field], str):
                    item[field] = Conversations.safe(item[field])
        truncated = len(items) > len(encoded)
        # Account for issued refs/envelopes; a large directory remains a usable partial result.
        while len(json.dumps(encoded, ensure_ascii=False).encode("utf-8")) > 7000:
            encoded.pop()
            truncated = True
        await self.conversations.get(self.subject, self.sid)  # Recheck after slow external reads.
        return {
            "tool": tool,
            "kind": kind,
            "items": encoded,
            "complete": complete and not truncated,
            "observed_at": datetime.now(UTC).isoformat(),
            "expires_at": expires.isoformat(),
            "version_digest": digest(jsonable_encoder(items)),
            "effect": "auxiliary_quote_write" if tool == "quote" else "read_only",
        }
