"""D2 structured protocol adapters, no model or new business executor."""

import logging
from datetime import UTC, datetime, timedelta

import httpx
from pydantic import Field

from core.access_lifecycle import intake_preview, personnel
from core.errors import ApprovalError
from core.graph.approval_service import digest
from core.graph.onboarding import PlanningRequest
from core.graph.onboarding_p5 import resolve_request
from core.graph.stages import issue_confirmation, verify_confirmation
from core.procurement import intake, supplier
from core.tools.payload import PreparedApproval

intake.ProcurementRequest.model_rebuild()

_PREVIEW_ERROR_CODES = {
    403: {
        "preview_arguments_invalid",
        "preview_authorization_binding_mismatch",
        "preview_authorization_expired",
        "preview_authorization_invalid",
        "preview_authorization_required",
        "preview_policy_denied",
        "preview_scope_changed",
        "preview_scope_forbidden",
    },
    409: {
        "plan_conflict",
        "preview_plan_conflict",
        "quote_already_ordered",
        "quote_binding_mismatch",
        "quote_catalog_changed",
        "quote_conflict",
        "quote_expired",
        "quote_invalid",
        "quote_total_mismatch",
        "supplier_admission_changed",
    },
    410: {"quote_expired"},
    503: {
        "preview_directory_required",
        "preview_policy_unavailable",
        "provider_policy_unavailable",
    },
}


def _preview_response_code(response: httpx.Response, *, mcp: bool) -> str | None:
    try:
        body = response.json()
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    error = body.get("error")
    code = error.get("code") if mcp and isinstance(error, dict) else body.get("detail")
    return code if isinstance(code, str) else None


class AssistantProcurementRequest(intake.ProcurementRequest):
    revision_of: str | None = Field(
        default=None, max_length=100, exclude_if=lambda value: value is None
    )


class Adapters:
    def __init__(self, service, subject, request):
        self.service, self.subject, self.http_request = service, subject, request

    async def prepare(self, business, payload, correction_id, *, initial=False):
        expires = datetime.now(UTC) + timedelta(minutes=15)
        if business in ("offboarding", "role_change"):
            from core.assistant.personnel_goal import AssistantPersonnelRequest
            from core.assistant.personnel_proposal import validate_source

            body = AssistantPersonnelRequest.model_validate(payload)
            if body.business_type != business:
                raise ApprovalError(422, "assistant_business_mismatch")
            source = await validate_source(self, body)
            original = body.original_intake()
            preview = await intake_preview.preview(self.service, self.subject, original)
            async with self.service.connection() as conn:
                binding = await intake_preview.context(conn, self.service, self.subject, original)
            if source:
                binding["model_source"] = source["binding"]
            return dict(
                body=body,
                binding=binding,
                expires=expires,
                preview={
                    "kind": "intake_confirmation",
                    "effects": preview["effects"],
                    "next_responsibility": preview["next_responsibility"],
                    **({"personnel": source["draft"]} if source else {}),
                },
                confirmation=preview["confirmation"],
            )
        if business == "procurement":
            from apps.api.procurement import get_settings_dep, get_supplier_access

            body = AssistantProcurementRequest.model_validate(payload)
            await self.check_batch(self.service, body.model_dump(mode="json"))
            if correction_id:
                async with self.service.connection() as conn:
                    correction = await (
                        await conn.execute(
                            "SELECT source_id FROM workspace_corrections WHERE id=%s AND tenant=%s "
                            "AND requester=%s AND source_kind='approval' "
                            "AND business_type='procurement'",
                            (correction_id, self.subject.tenant, self.subject.id),
                        )
                    ).fetchone()
                if not correction:
                    raise ApprovalError(403, "correction_source_forbidden")
                if body.revision_of and body.revision_of != correction["source_id"]:
                    raise ApprovalError(409, "correction_procurement_source_mismatch")
                body = body.model_copy(update={"revision_of": correction["source_id"]})
            source_revision = None
            if body.revision_of:
                from core.procurement.operations import authorize_parent, validate_revision

                async with self.service.connection() as conn:
                    parent = await self.service.row(conn, body.revision_of, self.subject)
                    await authorize_parent(self.service, conn, parent, self.subject, "revise")
                    source_revision = await validate_revision(conn, self.service, parent, body)
                    if not source_revision["orders"] and not source_revision["seats"]:
                        source_revision = None
            settings = get_settings_dep(self.http_request)
            async for access in get_supplier_access(self.http_request, settings, self.subject):
                _, context = await intake.resolve(
                    self.service,
                    self.subject,
                    body.facts_for_storage(),
                    client=access.client,
                    base_url=access.base_url,
                    bearer=access.bearer,
                    source_revision=source_revision,
                )
            intake.verify_reported_total(body, context)
            quotes = {q["quote"]: supplier.Quote.model_validate(q) for q in context.quotes}
            for q in quotes.values():
                expires = min(expires, datetime.fromtimestamp(q.expires_at, UTC))
            prepared = PreparedApproval(intake.snapshot_for(context), intake.plan_for(context))
            from core.graph.workflow import HttpPreviewClient
            from core.tools.grant import GrantError
            from core.tools.preview_auth import PreviewAuthority

            authority = PreviewAuthority(
                self.service, settings.provider_grant_secret.get_secret_value()
            )
            authorization = await authority.issue(
                self.subject,
                prepared.plan,
                {"department_id": context.department_id},
                procurement=True,
            )
            if settings.mockcorp_transport == "mcp_stdio":
                from core.tools.mcp_gateway import preview_client

                preview_adapter = preview_client(
                    settings, self.http_request.headers["authorization"]
                )
            else:
                preview_adapter = HttpPreviewClient(
                    settings.mockcorp_url,
                    self.http_request.headers["authorization"],
                    getattr(self.http_request.app.state, "supplier_client", None),
                )
            try:
                preview = await preview_adapter.preview(prepared.plan, authorization=authorization)
            except (httpx.HTTPStatusError, GrantError) as exc:
                if isinstance(exc, GrantError):
                    status, code = exc.status, exc.detail
                else:
                    status = exc.response.status_code
                    code = _preview_response_code(
                        exc.response, mcp=settings.mockcorp_transport == "mcp_stdio"
                    )
                # Log and expose only fixed status/code pairs, never supplier text.
                safe_code = (
                    code
                    if isinstance(code, str) and code in _PREVIEW_ERROR_CODES.get(status, ())
                    else None
                )
                logging.getLogger("caseflow.procurement.preview").warning(
                    "procurement_preview_rejected status=%s transport=%s detail=%s",
                    status,
                    settings.mockcorp_transport,
                    safe_code,
                )
                if safe_code is not None:
                    raise ApprovalError(status, safe_code) from exc
                raise ApprovalError(503, "assistant_procurement_preview_unavailable") from exc
            except (httpx.HTTPError, ValueError) as exc:
                logging.getLogger("caseflow.procurement.preview").warning(
                    "procurement_preview_transport_error transport=%s cause=%s",
                    settings.mockcorp_transport,
                    type(exc).__name__,
                )
                raise ApprovalError(503, "assistant_procurement_preview_unavailable") from exc
            if not preview.get("ready_for_approval", preview["ok"]):
                raise ApprovalError(409, "assistant_procurement_preview_blocked")
            return dict(
                body=body,
                binding=context.model_dump(mode="json"),
                expires=expires,
                quotes=quotes,
                source_revision=source_revision,
                prepared=prepared,
                preview={
                    "kind": "original_procurement_preview",
                    "total_cents": context.total_cents,
                    "policy_version": context.policy_version,
                    "full_plan_preview_ready": True,
                    **preview,
                    "manifest": intake.manifest(context),
                },
            )
        from apps.api.approvals import prepare_submission

        body = PlanningRequest.model_validate(payload)
        await self.check_batch(self.service, body.model_dump(mode="json"))
        if not body.target_person_ids or not body.auto_execute:
            raise ApprovalError(409, "onboarding_target_and_auto_flow_required")
        sid = self.http_request.path_params.get("sid")
        if sid:
            from core.assistant.onboarding_options import options
            from core.assistant.service import Conversations

            current = await options(Conversations(self.service), self.subject, str(sid))
            if any(
                p["person_id"] in body.target_person_ids and p["requested_changes"]
                for p in current["people"]
            ):
                raise ApprovalError(409, "assistant_onboarding_change_requires_hr_confirmation")
        prepared = await prepare_submission(
            body, self.subject, self.service, self.http_request, correction_id, deterministic=True
        )
        if (
            not isinstance(prepared, PreparedApproval)
            or prepared.snapshot.get("status") != "awaiting_approval"
        ):
            raise ApprovalError(409, "assistant_original_preview_blocked")
        if initial:
            body = body.model_copy(
                update={
                    "confirmed_plan_digest": digest(prepared.snapshot["plan"]),
                    "auto_confirmation": issue_confirmation(
                        self.service, body, self.subject, prepared.plan, prepared.snapshot
                    ),
                }
            )
        verify_confirmation(self.service, body, self.subject, prepared.plan, prepared.snapshot)
        # Original token expiry is a bound, not a fresh 15 minutes on each re-read.
        import json

        signed = json.loads(self.service.cipher.fernet.decrypt(body.auto_confirmation.encode()))
        expires = min(expires, datetime.fromisoformat(signed["expires_at"]))
        binding = {
            key: prepared.snapshot.get(key)
            for key in ("plan", "onboarding_p5", "procurement", "evidence")
        }
        for quote in (binding.get("procurement") or {}).get("quotes", []):
            expires = min(expires, datetime.fromtimestamp(quote["expires_at"], UTC))
        return dict(
            body=body,
            binding=binding,
            expires=expires,
            prepared=prepared,
            preview={
                "kind": "original_onboarding_preview",
                "ok": prepared.snapshot.get("preview", {}).get("ok", False),
                "full_plan_preview_ready": not bool(prepared.snapshot.get("procurement")),
                "effects": (
                    "可信 HR 与岗位模板已核对，原入职预演已完成；"
                    "附带采购沿用原报价、整单额度与批准检查，采购动作未包含在入职预演中。"
                    if prepared.snapshot.get("procurement")
                    else "可信 HR 与岗位模板已核对，原入职预演已完成。"
                ),
                "onboarding": {
                    **prepared.snapshot["onboarding_p5"],
                    "facts": prepared.snapshot.get("facts", {}),
                    "future_effective": datetime.fromisoformat(
                        prepared.snapshot["onboarding_p5"]["effective_at"]
                    )
                    > datetime.now(UTC),
                },
                **(
                    {
                        "manifest": intake.manifest(
                            intake.ProcurementContext.model_validate(
                                prepared.snapshot["procurement"]
                            )
                        )
                    }
                    if prepared.snapshot.get("procurement")
                    else {}
                ),
            },
        )

    async def check_batch(self, service, payload):
        from core.assistant.onboarding_batches import guard

        sid = self.http_request.path_params.get("sid")
        if sid:
            async with service.connection() as conn:
                await guard(conn, str(sid), payload)

    async def revalidate(self, bound, business, artifact, correction_id, *, revision_scope=None):
        """DB scope is rechecked on the same transaction; external reads already completed."""
        body = artifact["body"]
        await self.check_batch(bound, body.model_dump(mode="json"))
        if business in ("offboarding", "role_change"):
            from core.assistant.personnel_proposal import validate_source

            async with bound.connection() as conn:
                binding = await intake_preview.context(
                    conn, bound, self.subject, body.original_intake()
                )
            source = await validate_source(self, body, verify_external=False)
            if source:
                binding["model_source"] = source["binding"]
            if binding != artifact["binding"]:
                raise ApprovalError(409, "assistant_observation_changed")
        elif business == "procurement":
            if body.revision_of:
                from core.procurement.revisions import retained

                current_source = revision_scope
                if current_source is None:
                    async with bound.connection() as conn:
                        parent = await bound.row(conn, body.revision_of, self.subject)
                        current_source = await retained(conn, bound, parent)
                if not current_source["orders"] and not current_source["seats"]:
                    current_source = None
                if current_source != artifact["source_revision"]:
                    raise ApprovalError(409, "assistant_observation_changed")
            _, context = await intake.resolve(
                bound,
                self.subject,
                body.facts_for_storage(),
                client=None,
                base_url="",
                bearer="",
                confirmed_quotes=artifact["quotes"],
                source_revision=artifact["source_revision"],
            )
            if context.model_dump(mode="json") != artifact["binding"]:
                raise ApprovalError(409, "assistant_observation_changed")
        else:
            _, context = await resolve_request(
                bound, self.subject, body, correction_id=correction_id
            )
            if context != artifact["binding"]["onboarding_p5"]:
                raise ApprovalError(409, "assistant_observation_changed")
            procurement = artifact["binding"].get("procurement")
            if procurement:
                from core.procurement import policy
                from core.procurement.constraints import reasons

                async with bound.connection() as conn:
                    threshold, version = await policy.current_threshold(conn, self.subject.tenant)
                    reviews = await reasons(
                        conn,
                        self.subject.tenant,
                        context["department_id"],
                        procurement.get("quotes", []),
                    )
                    if (
                        threshold != procurement["threshold_cents"]
                        or version != procurement["policy_version"]
                        or reviews != procurement.get("review_reasons", [])
                    ):
                        raise ApprovalError(409, "assistant_observation_changed")
                    if procurement.get("source_demand"):
                        from core.procurement.onboarding import verify_demand

                        await verify_demand(
                            bound,
                            conn,
                            {
                                "tenant": self.subject.tenant,
                                "snapshot": artifact["prepared"].snapshot,
                            },
                        )
            verify_confirmation(
                bound, body, self.subject, artifact["prepared"].plan, artifact["prepared"].snapshot
            )

    async def submit(self, bound, business, artifact, key, correction_id):
        await self.revalidate(bound, business, artifact, correction_id)
        if business in ("offboarding", "role_change"):
            result = await personnel.create(
                bound,
                self.subject,
                artifact["body"].original_intake(),
                key,
                correction_id=correction_id,
                confirmation=artifact["confirmation"],
            )
            return {"kind": "personnel", "id": result["id"]}

        async def prepared():
            return artifact["prepared"]

        if business == "procurement" and artifact["body"].revision_of:
            from core.procurement.operations import execute

            async def revision_prepared(revision_scope):
                await self.revalidate(
                    bound, business, artifact, correction_id, revision_scope=revision_scope
                )
                return artifact["prepared"]

            result = await execute(
                bound,
                self.subject,
                artifact["body"].revision_of,
                key,
                "revise",
                artifact["body"],
                prepare=revision_prepared,
                correction_id=correction_id,
            )
            return {"kind": "approval", "id": result["id"]}

        result = await bound.create(
            artifact["body"],
            self.subject,
            key,
            prepared,
            correction_id=correction_id,
            replay_fingerprint=intake.initial_replay_fingerprint(artifact["body"])
            if business == "procurement"
            else None,
        )
        if "id" not in result:
            raise ApprovalError(409, "assistant_original_submission_blocked")
        return {"kind": "approval", "id": result["id"]}
