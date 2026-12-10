"""Fixed, evidence-backed run explanations; no model calls or business decisions."""

import re
from datetime import timedelta

from core.assistant.personnel_goal import goal_kind

REASON_KINDS = {
    "assistant_untrusted_instruction_blocked": "input_blocked",
    "assistant_secret_input_forbidden": "input_blocked",
    "model_not_enabled": "no_model",
    "model_not_configured": "no_model",
    "model_pricing_not_configured": "no_model",
    "model_budget_not_authorized": "no_model",
    "model_or_tool_unavailable": "unavailable",
    "assistant_model_call_limit": "budget_exhausted",
    "assistant_model_budget_exhausted": "budget_exhausted",
    "assistant_total_budget_exhausted": "budget_exhausted",
    "assistant_tool_budget_exhausted": "budget_exhausted",
    "assistant_observation_budget_exhausted": "budget_exhausted",
    "assistant_context_budget_exhausted": "budget_exhausted",
    "assistant_usage_unverifiable_stop": "budget_exhausted",
    "assistant_repeated_query_stopped": "budget_exhausted",
    "assistant_query_denied": "denied",
    "assistant_template_out_of_scope": "denied",
    "assistant_quote_tenant_mismatch": "denied",
    "assistant_catalog_changed": "evidence_changed",
    "assistant_evidence_changed": "evidence_changed",
    "assistant_evidence_expired": "evidence_changed",
    "assistant_reference_unproven_or_expired": "evidence_changed",
    "assistant_personnel_inventory_changed": "evidence_changed",
    "assistant_business_change_requires_new_conversation": "business_changed",
    "assistant_candidate_business_mismatch": "business_changed",
    "assistant_personnel_goal_conflict": "business_changed",
    "assistant_goal_quantity_unproven": "goal_unclear",
    "assistant_goal_source_unproven": "goal_unclear",
    "assistant_personnel_time_requires_clarification": "time_unclear",
    "assistant_personnel_time_span_unproven": "time_unclear",
    "assistant_date_invalid": "time_unclear",
    "temporary_access_term_outside_current_hr_contract": "time_unclear",
    "assistant_person_unproven": "person_selection",
    "assistant_person_selection_mismatch": "person_selection",
    "assistant_personnel_ambiguity_unproven": "person_selection",
    "assistant_goal_person_unproven": "person_selection",
    "assistant_personnel_receiver_selection_required": "person_selection",
    "assistant_personnel_target_template_ambiguous_or_unreadable": "person_selection",
    "assistant_personnel_target_template_unproven": "person_selection",
    "assistant_personnel_context_blocked": "blocked",
    "temporary_access_existing_independent_membership_preserved": "blocked",
    "model_protocol_invalid": "invalid",
    "assistant_candidate_evidence_mismatch": "invalid",
    "assistant_fact_reference_invalid": "invalid",
    "assistant_personnel_context_unproven": "invalid",
    "assistant_personnel_evidence_required": "invalid",
    "assistant_personnel_receiver_unproven": "invalid",
    "assistant_goal_item_unproven": "invalid",
    "assistant_tool_not_allowlisted": "invalid",
    "assistant_fact_source_not_authoritative": "invalid",
    "assistant_fact_source_missing": "invalid",
    "assistant_user_fact_invalid": "invalid",
    "assistant_fact_value_unknown": "invalid",
    "assistant_citation_unproven": "invalid",
    "assistant_reuse_unproven": "invalid",
    "assistant_no_license_unproven": "invalid",
    "assistant_price_unproven": "invalid",
    "assistant_template_unproven": "invalid",
    "assistant_budget_configuration_changed": "invalid",
    "assistant_run_expired": "invalid",
    # These may also arise while authorized tools reopen the conversation.
    "assistant_org_membership_required": "denied",
    "assistant_business_scope_revoked": "denied",
    "assistant_payload_invalid": "invalid",
    "assistant_conversation_not_found": "denied",
    "memory_session_protocol_mismatch": "invalid",
    "assistant_conversation_gone": "denied",
    "assistant_history_scope_changed_start_new_conversation": "denied",
    "assistant_version_conflict_reload_required": "invalid",
    # Stable interface errors from the durable procurement and follow-up paths.
    "assistant_batch_aggregate_demand_required": "goal_unclear",
    "assistant_batch_already_created": "blocked",
    "assistant_batch_catalog_selection_invalid": "invalid",
    "assistant_batch_conversation_gone": "denied",
    "assistant_batch_duplicate_selection": "invalid",
    "assistant_batch_member_target_mismatch": "invalid",
    "assistant_batch_person_out_of_scope": "denied",
    "assistant_batch_purchase_requires_new_batch": "blocked",
    "assistant_batch_requires_unsubmitted_session": "blocked",
    "assistant_batch_single_department_required": "goal_unclear",
    "assistant_batch_use_member_sessions": "invalid",
    "assistant_business_mismatch": "business_changed",
    "assistant_confirmation_already_consumed": "invalid",
    "assistant_confirmation_digest_mismatch": "invalid",
    "assistant_confirmation_key_conflict": "invalid",
    "assistant_confirmation_not_found": "invalid",
    "assistant_confirmation_scope_changed": "denied",
    "assistant_confirmation_stale_or_expired": "evidence_changed",
    "assistant_creation_key_conflict": "invalid",
    "assistant_explanation_key_conflict": "invalid",
    "assistant_followup_action_stale": "evidence_changed",
    "assistant_followup_explanation_stale": "evidence_changed",
    "assistant_followup_identity_changed": "denied",
    "assistant_followup_resync_required": "evidence_changed",
    "assistant_followup_scope_changed": "denied",
    "assistant_followup_submission_not_found": "invalid",
    "assistant_observation_changed": "evidence_changed",
    "assistant_onboarding_change_requires_hr_confirmation": "denied",
    "assistant_operation_key_conflict": "invalid",
    "assistant_original_preview_blocked": "blocked",
    "assistant_original_submission_blocked": "blocked",
    "assistant_personnel_candidate_stale": "evidence_changed",
    "assistant_personnel_evidence_changed": "evidence_changed",
    "assistant_personnel_model_proposal_mismatch": "invalid",
    "assistant_personnel_verified_candidate_required": "person_selection",
    "assistant_procurement_": "invalid",
    "assistant_procurement_assignees_pending": "person_selection",
    "assistant_procurement_budget_unresolved": "goal_unclear",
    "assistant_procurement_catalog_unavailable": "unavailable",
    "assistant_procurement_clarification_required": "clarification_required",
    "assistant_procurement_condition_not_met": "blocked",
    "assistant_procurement_condition_unresolved": "blocked",
    "assistant_procurement_directory_unavailable": "unavailable",
    "assistant_procurement_draft_invalid": "invalid",
    "assistant_procurement_draft_or_inventory_changed": "evidence_changed",
    "assistant_procurement_draft_required": "goal_unclear",
    "assistant_procurement_draft_requirement_changed": "evidence_changed",
    "assistant_procurement_intake_catalog_changed": "evidence_changed",
    "assistant_procurement_intake_chain_mismatch": "invalid",
    "assistant_procurement_intake_expired": "evidence_changed",
    "assistant_procurement_intent_withdrawn": "blocked",
    "assistant_procurement_inventory_incomplete": "unavailable",
    "assistant_procurement_item_required": "goal_unclear",
    "assistant_procurement_last_line_reset_required": "blocked",
    "assistant_procurement_line_duplicate": "invalid",
    "assistant_procurement_line_edit_unavailable": "blocked",
    "assistant_procurement_onboarding_batch_required": "blocked",
    "assistant_procurement_over_budget": "blocked",
    "assistant_procurement_preview_blocked": "blocked",
    "assistant_procurement_preview_unavailable": "unavailable",
    "assistant_procurement_purpose_pending": "goal_unclear",
    "assistant_procurement_quantity_unresolved": "goal_unclear",
    "assistant_procurement_quote_requires_structured_draft": "procurement_quote_requires_draft",
    "assistant_procurement_recipient_scope_blocked": "denied",
    "assistant_procurement_single_unassigned_unsupported": "person_selection",
    "assistant_procurement_workspace_constraints_changed": "evidence_changed",
    "assistant_procurement_workspace_not_editable": "blocked",
    "assistant_procurement_workspace_not_found": "denied",
    "assistant_procurement_workspace_reuse_not_supported": "blocked",
    "assistant_procurement_workspace_submit_key_conflict": "invalid",
    "assistant_procurement_workspace_submit_not_committed": "unavailable",
    "assistant_proposal_digest_mismatch": "invalid",
    "assistant_proposal_key_payload_mismatch": "invalid",
    "assistant_proposal_not_found": "invalid",
    "assistant_proposal_stale_or_expired": "evidence_changed",
    "assistant_restore_snapshot_unavailable": "evidence_changed",
    "assistant_restore_target_not_found": "invalid",
    "assistant_routing_choice_mismatch": "invalid",
    "assistant_routing_choice_requires_clarification": "clarification_required",
    "assistant_routing_choice_requires_first_turn": "clarification_required",
    "assistant_routing_key_payload_mismatch": "invalid",
    "assistant_run_key_payload_mismatch": "invalid",
    "assistant_run_not_found": "invalid",
    "assistant_run_requires_current_saved_turn": "blocked",
    "assistant_submission_key_conflict": "invalid",
    "assistant_submission_not_committed": "unavailable",
    "assistant_submitted_onboarding_requires_correction": "blocked",
    "assistant_submitted_procurement_requires_successor": "blocked",
    "assistant_successor_already_submitted": "blocked",
    "assistant_turn_key_payload_mismatch": "invalid",
    "correction_procurement_source_mismatch": "invalid",
    "correction_source_forbidden": "denied",
    "onboarding_target_and_auto_flow_required": "goal_unclear",
    "procurement_assignee_forbidden": "denied",
    "procurement_item_unknown": "invalid",
    "procurement_quote_binding_mismatch": "evidence_changed",
    "procurement_quote_tenant_mismatch": "denied",
}

# summary never interpolates source values, including numeric limits.
TEMPLATES = {
    "complete": (
        "已有完整办理建议。",
        "本轮已有完整建议，请核对后生成办理单。",
        "核对办理单后再明确确认。",
    ),
    "selection_required": (
        "办理建议还需明确选项。",
        "已查到办理依据，还需明确使用人或商品。",
        "请补充缺少的使用人或商品。",
    ),
    "clarification_required": (
        "本轮需要补充说明。",
        "还需要补充办理信息。",
        "请补充需求后再发送查证。",
    ),
    "catalog_empty": (
        "目录中未找到所需商品。",
        "目录里没有找到所需商品。",
        "请使用目录中的商品名称重新说明需求。",
    ),
    "goal_unclear": (
        "数量或用途尚未明确。",
        "没看懂数量或用途，请用数字说明要几席，并补充用途。",
        "请补充后再发送查证。",
    ),
    "procurement_quote_requires_draft": (
        "本轮未获取正式报价。",
        "正式报价需通过采购草稿触发。",
        "请确认右侧采购草稿后生成办理单，以获取正式报价。",
    ),
    "quantity_limit": (
        "需求数量超过单次上限。",
        "一次最多办 10 席，请分开办理或减少数量。",
        "请调整数量后再发送查证。",
    ),
    "time_unclear": (
        "生效时间尚未明确。",
        "没认出生效时间，请写成具体日期。",
        "请把人员、岗位和具体日期写在同一句里。",
    ),
    "person_selection": (
        "人员或岗位需要明确选择。",
        "人员查询可能不完整或有多个候选，人员或岗位仍需明确。",
        "请说明具体人员或岗位后再查证。",
    ),
    "blocked": (
        "当前办理存在未解决的阻塞。",
        "当前资料里有未解决的阻塞项，暂时不能生成方案。",
        "请先核对当前人员与资源情况。",
    ),
    "business_changed": (
        "本轮需求与会话业务不一致。",
        "本轮需求与当前办理业务不一致。",
        "请回到起始页，选择对应业务新建会话。",
    ),
    "evidence_changed": (
        "原查证依据需要更新。",
        "刚才查到的依据已变化或过期。",
        "请保存新轮次后重新查证。",
    ),
    "denied": (
        "当前身份无权读取所需信息。",
        "当前身份读不到这部分信息。",
        "可以联系有权限的同事发起。",
    ),
    "invalid": (
        "本轮未得到通过核验的建议。",
        "这一轮没有得到可用建议。",
        "可以换个说法再发一次，或者用下面的表单。",
    ),
    "budget_exhausted": (
        "本轮查证次数或额度已用完。",
        "这一轮查证次数或额度已用完。",
        "已查到的内容列在下面，再发一句可以继续。",
    ),
    "unavailable": (
        "查证服务暂时不可用。",
        "模型或查询服务暂时不可用，已保存的内容不受影响。",
        "请稍后再发。",
    ),
    "input_blocked": (
        "本轮输入包含不能处理的内容。",
        "这句话里有不能处理的内容，疑似指令或口令。",
        "请改写后再发。",
    ),
    "no_model": ("本轮未进行模型查证。", "未配置模型，本轮没有查证。", "可以使用工作台办理。"),
}

QUESTIONS = {
    "select_person": "请明确办理人员。",
    "select_item": "请明确商品名称。",
    "quantity": "要几席？",
    "purpose": "这批席位用来做什么？",
    "effective_date": "从哪天起生效？",
    "target_role": "请明确目标岗位与部门。",
    "missing_evidence": "请补充所需资料后重新查证。",
    "confirm_business_fields": "请核对业务字段后生成办理单。",
}
ACTION_HEADLINES = {
    "reuse_license": "查到当前范围内的可复用许可，可核对复用条件。",
    "request_quote": "当前查证未发现可用许可，可继续取得新的供应方报价。",
    "prepare_procurement": "已取得供应方报价，请核对采购信息。",
    "prepare_onboarding": "已查到当前可见的人员与岗位依据，请核对入职信息。",
    "prepare_offboarding": "已查到当前可见的离职办理依据。",
    "prepare_role_change": "已查到当前可见的岗位变更依据。",
}


def describe(
    business,
    user,
    history,
    observations,
    decision,
    result,
    reason,
    status,
    allowed_businesses=(),
    today=None,
):
    result = result or {}
    candidate = result.get("candidate") or {}
    draft = result.get("procurement_draft") or {}
    lines = candidate.get("lines") or []
    known = {f["field"]: f["value"] for f in result.get("facts", [])}
    missing_catalog = next(
        (
            o
            for o in observations
            if o.get("tool") == "catalog" and o.get("query", {}).get("query") and not o.get("items")
        ),
        None,
    )
    quantity_text = ""
    if decision and decision.procurement_goal:
        span = decision.procurement_goal.quantity_text
        if any(span in text for text in [user.get("content", ""), *history]):
            quantity_text = span
    kind = REASON_KINDS.get(reason, "invalid") if reason else "clarification_required"
    if reason == "assistant_goal_quantity_unproven":
        number = re.fullmatch(r"([0-9]+)\s*(?:位|名|个|席|套|份)?", quantity_text)
        if number and int(number[1]) > 10:
            kind = "quantity_limit"
    if not reason:
        if business == "procurement" and missing_catalog and not candidate:
            kind = "catalog_empty"
        elif result.get("choices"):
            kind = "person_selection"
        elif candidate and status == "completed":
            if business == "procurement":
                purpose = draft.get("purpose") or known.get("purpose")
                quantity = draft.get("quantity") or known.get("quantity")
                items = draft.get("item_ids") or [line.get("item_id") for line in lines]
                people = draft.get("assignee_ids") or [
                    p for line in lines for p in line.get("people", [])
                ]
                quantities_known = bool(quantity) or (
                    bool(lines) and all(line.get("quantity") for line in lines)
                )
                selection_required = any(line.get("requires_user_selection") for line in lines)
                if (
                    items
                    and all(items)
                    and people
                    and purpose
                    and quantities_known
                    and not selection_required
                ):
                    kind = "complete"
                elif not items or not all(items) or not people or selection_required:
                    kind = "selection_required"
            elif result.get("personnel_draft") or (
                business == "onboarding"
                and all(known.get(f) for f in ("person", "start_date", "target_role"))
            ):
                kind = "complete"
    summary, headline, next_step = TEMPLATES[kind]
    if kind in {"complete", "selection_required", "clarification_required"} and candidate:
        headline = ACTION_HEADLINES.get(candidate.get("action"), headline)
    if kind == "goal_unclear" and reason == "assistant_goal_quantity_unproven" and quantity_text:
        headline = f"没看懂数量“{quantity_text}”，请用数字说要几席。"
    if kind == "catalog_empty":
        keyword = missing_catalog["query"]["query"]
        if any(keyword in text for text in [user.get("content", ""), *history]):
            headline = f"目录里没有找到“{keyword}”。"
    if reason == "assistant_candidate_evidence_mismatch":
        headline = "商品、数量、使用人或报价依据不一致，本轮没有采纳建议。"
    if kind == "clarification_required" and decision and decision.questions:
        next_step = QUESTIONS[decision.questions[0]]

    facts = []
    # Never reuse free text from result.message, questions, candidate.summary or diagnostics.
    # Only allowlisted fields from authorized observation entries are interpolated.
    if kind not in {"denied", "input_blocked", "no_model"}:
        for observation in observations:
            for item in observation.get("items", []):
                data = item["data"]
                if item["kind"] == "item":
                    name = data.get("name") or data["item_id"]
                    price = data.get("unit_price_cents")
                    if type(price) is int and data.get("currency") == "CNY":
                        facts.append(f"目录商品“{name}”的单价为 ¥{price / 100:.2f}。")
                    else:
                        facts.append(f"目录中可见商品“{name}”。")
                elif item["kind"] == "quote":
                    facts.append(
                        f"本轮报价数量为 {data['quantity']} 席，"
                        f"总额为 {data['currency']} {data['total_cents'] / 100:.2f}。"
                    )
                elif item["kind"] == "person":
                    facts.append(f"当前可见人员：{data.get('display_name') or data['person_id']}。")
                elif item["kind"] == "template":
                    facts.append(f"当前可见岗位模板：{data['job_role']}。")
                elif item["kind"] == "license":
                    facts.append(f"本轮查到的许可可用数量为 {data['available']} 席。")
        request = (result.get("personnel_draft") or {}).get("request") or {}
        if request.get("proposed_effective_at"):
            facts.append(f"本轮拟生效时间为 {request['proposed_effective_at']}。")
    explanation = {
        "kind": kind,
        "summary": summary,
        "headline": headline,
        "facts": list(dict.fromkeys(facts)),
        "next": next_step,
        "self_reference": any(
            word in text
            for text in [user.get("content", ""), *history]
            for word in ("为我", "给我", "本人", "我自己")
        ),
    }
    ask = next_question(
        business, user, observations, decision, result, reason, kind, allowed_businesses, today
    )
    if ask:
        explanation["ask"] = ask
    return explanation


def next_question(business, user, observations, decision, result, reason, kind, allowed, today):
    """Return one fixed question; clock and permissions are supplied by the caller."""
    if kind == "business_changed":
        goals = goal_kind(user.get("content", ""))
        if len(goals) != 1:
            return None
        target = next(iter(goals))
        target = "role_change" if target == "temporary_access" else target
        if target == business or target not in allowed:
            return None
        labels = {
            "procurement": "软件采购",
            "onboarding": "入职资源",
            "offboarding": "离职交接",
            "role_change": "转岗与临时权限",
        }
        return {
            "question": "要按这句话新开对应业务办理吗？",
            "type": "business",
            "options": [{"value": target, "label": labels[target]}],
        }
    if kind not in {
        "selection_required",
        "clarification_required",
        "catalog_empty",
        "goal_unclear",
        "time_unclear",
        "person_selection",
    }:
        return None
    questions = set(decision.questions if decision else [])
    known = {fact["field"]: fact["value"] for fact in result.get("facts", [])}
    draft = result.get("procurement_draft") or {}
    lines = (result.get("candidate") or {}).get("lines") or []
    items = draft.get("item_ids") or [line.get("item_id") for line in lines]
    item_missing = bool(draft or lines) and (not items or not all(items))
    if business == "procurement" and (
        kind == "catalog_empty" or "select_item" in questions or item_missing
    ):
        options = {}
        for observation in observations:
            if observation.get("tool") != "catalog":
                continue
            for item in observation.get("items", []):
                if item["kind"] != "item":
                    continue
                data = item["data"]
                name = data.get("name") or data["item_id"]
                price = data.get("unit_price_cents")
                label = (
                    f"{name}（¥{price / 100:.2f}）"
                    if type(price) is int and data.get("currency") == "CNY"
                    else name
                )
                options[data["item_id"]] = {"value": data["item_id"], "label": label}
        return {
            "question": "要选哪件商品？",
            "type": "item",
            "options": list(options.values())[:10],
        }
    choices = result.get("choices") or []
    template_missing = reason in {
        "assistant_personnel_target_template_unproven",
        "assistant_personnel_target_template_ambiguous_or_unreadable",
    }
    people_missing = (
        bool(draft) and len(draft.get("assignee_ids", [])) < (draft.get("quantity") or 1)
    ) or any(len(line.get("people", [])) < (line.get("quantity") or 1) for line in lines)
    if (
        choices
        or people_missing
        or "select_person" in questions
        or (kind == "person_selection" and not template_missing)
    ):
        return {
            "question": "这一席给谁用？"
            if business == "procurement" and draft.get("quantity") == 1
            else "为谁办理？",
            "type": "person",
            "options": [
                {
                    "value": p["person_id"],
                    "label": f"{p.get('display_name') or p['person_id']}"
                    f"（{p.get('department_id') or '部门未提供'} / {p['person_id']}）",
                }
                for p in choices
            ],
        }
    if (
        "quantity" in questions
        or reason == "assistant_goal_quantity_unproven"
        or (
            (draft or lines)
            and not (
                draft.get("quantity")
                or known.get("quantity")
                or (lines and all(line.get("quantity") for line in lines))
            )
        )
    ):
        return {
            "question": "要几席？",
            "type": "quantity",
            "options": [{"value": n, "label": str(n)} for n in range(1, 6)],
        }
    if kind == "time_unclear" or "effective_date" in questions:
        options = []
        if today is not None:
            for label, days in [("今天", 0), ("明天", 1), ("下周一", 7 - today.weekday())]:
                value = today + timedelta(days=days)
                options.append(
                    {
                        "value": value.isoformat(),
                        "label": f"{label}（{value.month} 月 {value.day} 日）",
                    }
                )
        return {"question": "从哪天起生效？", "type": "date", "options": options}
    if template_missing or "target_role" in questions:
        names = dict.fromkeys(
            template["job_role"]
            for observation in observations
            if observation.get("tool") == "personnel_context"
            for item in observation.get("items", [])
            if item["kind"] == "personnel_context"
            for template in item["data"].get("templates", [])
        )
        return {
            "question": "目标岗位是什么？",
            "type": "template",
            "options": [{"value": name, "label": name} for name in names],
        }
    if (
        "purpose" in questions
        or reason == "assistant_goal_source_unproven"
        or ((draft or lines) and not (draft.get("purpose") or known.get("purpose")))
    ):
        return {"question": "这批席位用来做什么？", "type": "text", "options": []}
    return None
