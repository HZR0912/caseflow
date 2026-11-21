"""Revalidate the persisted model candidate before original D2 confirmation/submit."""

from core.assistant.queries import ReadTools
from core.assistant.service import Conversations
from core.errors import ApprovalError
from core.graph.approval_service import digest


async def validate_source(adapter, body, *, verify_external=True):
    source = body.model_source
    if not source:
        return None
    sid = str(adapter.http_request.path_params["sid"])
    conversations = Conversations(adapter.service)
    view = await conversations.get(adapter.subject, sid)
    if not view["turns"] or view["turns"][-1]["turn_key"] != source.turn_key:
        raise ApprovalError(409, "assistant_personnel_candidate_stale")
    async with adapter.service.connection() as conn:
        run = await (
            await conn.execute(
                "SELECT * FROM assistant_runs WHERE session_id=%s AND turn_key=%s",
                (sid, source.turn_key),
            )
        ).fetchone()
    if not run or run["status"] != "completed" or run["source_version"] != source.source_version:
        raise ApprovalError(409, "assistant_personnel_verified_candidate_required")
    payload = conversations.open(adapter.subject, sid, run["payload"])
    draft = (payload.get("decision") or {}).get("personnel_draft")
    if not draft or body.model_dump(mode="json") != draft["request"]:
        raise ApprovalError(422, "assistant_personnel_model_proposal_mismatch")
    from apps.api.assets import get_inventory_service
    from apps.api.procurement import get_settings_dep

    settings = get_settings_dep(adapter.http_request)
    override = adapter.http_request.app.dependency_overrides.get(get_inventory_service)
    inventory = (
        override()
        if override
        else get_inventory_service(adapter.http_request, adapter.service, settings)
    )
    tools = ReadTools(
        conversations, adapter.subject, sid, adapter.http_request, settings, inventory
    )
    if verify_external:
        await tools.reauthorize(payload["observations"])
    else:
        from core.assistant.personnel_context import observe

        context = next(o for o in payload["observations"] if o["tool"] == "personnel_context")
        data = context["items"][0]["data"]
        current = await observe(
            tools, {"person_id": body.target_person_id}, saved=data, verify_external=False
        )
        if digest(current) != digest(data):
            raise ApprovalError(409, "assistant_personnel_evidence_changed")
    return dict(
        draft=draft,
        binding=dict(source=source.model_dump(), context_digest=draft["context_digest"]),
    )
