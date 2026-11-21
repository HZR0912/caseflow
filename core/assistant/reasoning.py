"""Validate evidence-backed next steps; render short activity, never hidden reasoning."""

from datetime import UTC, date, datetime

from core.assistant.candidate_links import validate_procurement
from core.assistant.evidence import EvidenceError, person_resolved
from core.errors import ApprovalError

QUESTIONS = {
    "select_person": "存在多个候选人员，请明确选择具体人员。",
    "select_item": "请明确选择商品。",
    "quantity": "请明确需要的数量。",
    "purpose": "请补充办理用途。",
    "effective_date": "请明确生效日期。",
    "target_role": "请明确目标岗位与部门。",
    "missing_evidence": "当前资料不足，请补充或重新查证。",
    "confirm_business_fields": "请检查业务字段，生成并确认具体方案后才能提交。",
}
ACTIONS = {
    "reuse_license": "查到当前范围内的可复用许可，可优先核对复用条件。",
    "request_quote": "当前查证未发现可用许可，可继续取得新的供应方报价。",
    "prepare_procurement": "已取得供应方报价，可核对采购字段并生成待确认方案。",
    "prepare_onboarding": "已查到当前可见的人员与岗位依据，可核对入职办理字段。",
    "prepare_offboarding": "已查到当前可见人员，可补齐离职字段并发起原审批流程。",
    "prepare_role_change": "已查到当前可见人员，可补齐转岗字段并发起原审批流程。",
}


def project(decision, business, user, observations, history=()):
    if decision.intent != business:
        raise ApprovalError(422, "assistant_business_change_requires_new_conversation")
    now = datetime.now(UTC).isoformat()
    sources = {}
    groups = {}
    parents = {}
    for observation in observations:
        if observation["expires_at"] <= now:
            continue
        groups[observation["ref"]] = observation
        for item in observation["items"]:
            sources[item["ref"]] = item
            parents[item["ref"]] = observation
    result = {
        "intent": business,
        "facts": [],
        "questions": [QUESTIONS[q] for q in decision.questions],
        "candidate": None,
    }
    mapping = {
        "person": ("person", "person_id"),
        "item": ("item", "item_id"),
        "source_license": ("license", "order_id"),
        "quoted_total_cents": ("quote", "total_cents"),
        "target_role": ("template", "job_role"),
        "start_date": ("person", "employment_start"),
        "end_date": ("person", "employment_end"),
    }
    for index, fact in enumerate(decision.facts):
        if fact.source == "user":
            if (
                fact.field not in {"quantity", "purpose", "start_date", "end_date"}
                or fact.source_field != fact.field
            ):
                raise ApprovalError(422, "assistant_fact_source_not_authoritative")
            if fact.source_field not in user["facts"]:
                raise ApprovalError(422, "assistant_fact_source_missing")
            value = user["facts"][fact.source_field]
            if fact.field == "quantity" and (type(value) is not int or not 1 <= value <= 100):
                raise ApprovalError(422, "assistant_user_fact_invalid")
            if fact.field == "purpose" and (not isinstance(value, str) or not value.strip()):
                raise ApprovalError(422, "assistant_user_fact_invalid")
            if fact.field in {"start_date", "end_date"}:
                date.fromisoformat(value)
        else:
            source = sources.get(fact.source)
            if not source or mapping.get(fact.field) != (source["kind"], fact.source_field):
                raise EvidenceError(
                    "assistant_fact_reference_invalid",
                    path=f"facts[{index}].source_field",
                    field=fact.field,
                    source=fact.source,
                    kind=source["kind"] if source else None,
                    source_field=fact.source_field,
                    expected="/".join(mapping.get(fact.field, ("user", fact.field))),
                    actual="missing_source" if not source else "field_kind_mismatch",
                )
            value = source["data"].get(fact.source_field)
            if value is None:
                raise ApprovalError(422, "assistant_fact_value_unknown")
        result["facts"].append(
            {
                "field": fact.field,
                "value": value,
                "source": fact.source,
                "source_field": fact.source_field,
            }
        )
    # No implicit identity selection, even when the model tries to silently choose one homonym.
    people = list(
        {i["data"]["person_id"]: i for i in sources.values() if i["kind"] == "person"}.values()
    )
    if (
        business in {"offboarding", "role_change"}
        and "select_person" in decision.questions
        and not any(
            g.get("tool") == "people" and (not g["complete"] or len(g["items"]) > 1)
            for g in groups.values()
        )
    ):
        raise ApprovalError(422, "assistant_personnel_ambiguity_unproven")
    selected = user["facts"].get("selected_person_id")
    if selected and selected not in {i["data"]["person_id"] for i in people}:
        raise ApprovalError(422, "assistant_person_selection_mismatch")
    referenced = {
        f.source
        for f in decision.facts
        if f.source in sources and sources[f.source]["kind"] == "person"
    }
    if decision.candidate:
        referenced.update(
            r
            for r in decision.candidate.evidence
            if r in sources and sources[r]["kind"] == "person"
        )
    for fact in decision.facts:
        if fact.source in sources and sources[fact.source]["kind"] == "template":
            parent_ref = parents[fact.source].get("query", {}).get("ref")
            if parent_ref in sources and sources[parent_ref]["kind"] == "person":
                referenced.add(parent_ref)
    ambiguous = any(not person_resolved(sources[r], parents.get(r), user) for r in referenced)
    if ambiguous:
        result["questions"] = ["人员查询可能不完整或有多个候选，请缩小查询或明确选择当前合法人员。"]
        result["facts"] = [
            f
            for f in result["facts"]
            if f["field"] not in {"person", "start_date", "end_date", "target_role"}
        ]
        result["choices"] = [
            {
                "person_id": p["data"]["person_id"],
                "display_name": p["data"].get("display_name"),
                "department_id": p["data"].get("department_id"),
            }
            for p in people
        ]
        if decision.procurement_goal:
            from core.assistant.procurement_goal import project_goal

            result["procurement_draft"] = project_goal(
                decision.procurement_goal, business, user, sources, parents, history=history
            )
        return result
    if selected and any(f["field"] == "person" and f["value"] != selected for f in result["facts"]):
        raise ApprovalError(422, "assistant_person_selection_mismatch")
    if decision.candidate:
        candidate = decision.candidate
        cited = []
        for ref in candidate.evidence:
            if ref not in groups and ref not in sources:
                raise ApprovalError(422, "assistant_citation_unproven")
            cited.append(groups.get(ref) or sources[ref])
        action = candidate.action
        if (
            action in {"reuse_license", "request_quote", "prepare_procurement"}
            and business != "procurement"
        ):
            raise ApprovalError(422, "assistant_candidate_business_mismatch")
        if action == "reuse_license" and not any(
            c.get("kind") == "license" and c.get("data", {}).get("available", 0) > 0 for c in cited
        ):
            raise ApprovalError(422, "assistant_reuse_unproven")
        if action == "request_quote" and not any(
            c.get("tool") == "licenses" and c["complete"] and not c["items"] for c in cited
        ):
            raise ApprovalError(422, "assistant_no_license_unproven")
        if action == "prepare_procurement" and not any(
            c.get("kind") == "quote" and type(c.get("data", {}).get("total_cents")) is int
            for c in cited
        ):
            raise ApprovalError(422, "assistant_price_unproven")
        if action.startswith("prepare_") and action != "prepare_procurement":
            cited_people = {
                c["data"]["person_id"] for c in cited if c.get("kind") == "person" and "data" in c
            }
            if action != "prepare_" + business or len(cited_people) != 1:
                raise ApprovalError(422, "assistant_person_unproven")
            if selected and cited_people != {selected}:
                raise ApprovalError(422, "assistant_person_selection_mismatch")
            for fact in decision.facts:
                source = sources.get(fact.source)
                if (
                    source
                    and source["kind"] in {"person", "template"}
                    and source["data"].get("person_id") not in cited_people
                ):
                    raise EvidenceError(
                        "assistant_candidate_evidence_mismatch",
                        path="facts",
                        field=fact.field,
                        source=fact.source,
                        kind=source["kind"],
                        expected="same_person_template",
                        actual="different_person",
                    )
            if business == "onboarding" and not any(
                c.get("kind") == "template" and c.get("data", {}).get("person_id") in cited_people
                for c in cited
            ):
                raise ApprovalError(422, "assistant_template_unproven")
        lines = None
        if business == "procurement":
            draft = None
            if decision.procurement_goal:
                from core.assistant.procurement_goal import project_goal

                draft = project_goal(
                    decision.procurement_goal, business, user, sources, parents, history=history
                )
            lines = validate_procurement(
                candidate, result["facts"], user, sources, groups, parents, draft
            )
        result["candidate"] = {
            "action": action,
            **({"lines": lines} if lines is not None else {}),
            "summary": ACTIONS[action],
            "evidence": candidate.evidence,
            "executable": False,
            "requires_explicit_proposal_confirmation": True,
        }
        if lines and any(line["coverage"] == "partial" for line in lines):
            result["candidate"]["summary"] = (
                "仅有部分数量的可复用许可；剩余需求仍须查证报价并明确分配。"
            )
    if decision.procurement_goal:
        from core.assistant.procurement_goal import project_goal

        result["procurement_draft"] = project_goal(
            decision.procurement_goal, business, user, sources, parents, history=history
        )
    if decision.personnel_goal:
        from core.assistant.personnel_goal import project_goal as personnel_goal

        result["personnel_draft"] = personnel_goal(decision, business, user, sources, parents)
    if business in {"offboarding", "role_change"}:
        contexts = [i["data"] for i in sources.values() if i["kind"] == "personnel_context"]
        result["blockers"] = sorted({b for c in contexts for b in c["blockers"]})
        if business == "offboarding":
            result["blockers"].extend(
                r["system"] + "/" + r["resource_id"] + ":qualified_receiver_required"
                for c in contexts
                for r in c["resources"]
                if r["requires_handover"] and not r["candidates"]
            )
        if result["candidate"] and contexts and result["blockers"]:
            raise ApprovalError(409, "assistant_personnel_context_blocked")
        # Legacy D3 person-only suggestions remain read-only and cannot produce a
        # D6 draft. Once personnel context is cited, its full contract is required.
        if result["candidate"] and contexts and not decision.personnel_goal:
            raise ApprovalError(422, "assistant_personnel_evidence_required")
    return result
