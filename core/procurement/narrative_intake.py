"""Narrative intake routes to the same catalog/quote confirmation as the form."""

from core.guardrails.intent import RuleIntentClassifier
from core.memory.organization import ensure_active_member


async def route_intake(service, subject, request):
    intent = RuleIntentClassifier().classify(request.conversation_text)
    if intent.intent != "purchase_software" or intent.route != "route":
        return None
    await service.require(subject, "approval.create")
    async with service.connection() as conn:
        await ensure_active_member(conn, subject)
    # Narrative prices, users and supplier identifiers are not trusted facts.
    # The workspace requires catalog selection, scoped users and a fresh quote.
    return {
        "status": "procurement_intake_required",
        "business_type": "procurement",
        "draft": {"purpose": request.conversation_text},
        "required_fields": ["lines", "assignee_ids", "purpose", "expected_total_cents"],
        "confirmation_required": True,
        "submitted": False,
    }
