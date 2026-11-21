"""Copy model-selected evidence into typed P6 intake; relative dates use server time."""

import re
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from pydantic import Field

from core.access_lifecycle.personnel_contracts import PersonnelIntake
from core.assistant.evidence import person_resolved
from core.errors import ApprovalError
from core.graph.approval_service import digest
from core.graph.contracts import StrictModel

LOCAL = ZoneInfo("Asia/Shanghai")


class ModelSource(StrictModel):
    turn_key: str
    source_version: int
    evidence: list[str]
    draft_digest: str


class AssistantPersonnelRequest(PersonnelIntake):
    model_source: ModelSource | None = Field(default=None, exclude_if=lambda v: v is None)
    suggested_recipients: list[dict] = Field(default_factory=list, exclude_if=lambda v: not v)

    def original_intake(self):
        return PersonnelIntake.model_validate(
            self.model_dump(mode="json", exclude={"model_source", "suggested_recipients"})
        )


def goal_kind(text):
    found = set()
    for kind, words in (
        ("offboarding", ("离职", "辞职", "终止雇佣")),
        ("role_change", ("转岗", "调岗", "岗位变更")),
        ("temporary_access", ("临时权限", "临时授权", "临时访问")),
        ("onboarding", ("入职",)),
        ("procurement", ("采购", "购买")),
    ):
        if any(word in text for word in words):
            found.add(kind)
    return found


def parse_time(span, text, anchor):
    if not span or span not in text:
        raise ApprovalError(422, "assistant_personnel_time_span_unproven")
    now = datetime.fromisoformat(anchor).astimezone(LOCAL)
    if span in {"现在", "立即", "即刻"}:
        return now.astimezone(UTC).isoformat()
    match = re.fullmatch(r"(\d{1,4})(分钟|小时|天)后(?:到期|失效|回收)?", span)
    if match:
        amount = int(match[1])
        value = now + timedelta(**{dict(分钟="minutes", 小时="hours", 天="days")[match[2]]: amount})
    elif match := re.fullmatch(r"(今天|明天)\s*(\d{1,2}):(\d{2})", span):
        value = datetime.combine(
            now.date() + timedelta(days=match[1] == "明天"),
            time(int(match[2]), int(match[3])),
            LOCAL,
        )
    else:
        try:
            value = datetime.fromisoformat(
                span.replace("年", "-").replace("月", "-").replace("日", "")
            )
            if value.tzinfo is None:
                value = value.replace(tzinfo=LOCAL)
        except ValueError as exc:
            raise ApprovalError(422, "assistant_personnel_time_requires_clarification") from exc
    return value.astimezone(UTC).isoformat()


def project_goal(decision, business, user, sources, parents):
    goal = decision.personnel_goal
    expected = "offboarding" if goal.operation == "offboarding" else "role_change"
    if business != expected or goal_kind(user["content"]) != {goal.operation}:
        raise ApprovalError(422, "assistant_personnel_goal_conflict")
    person, context = sources.get(goal.person), sources.get(goal.context)
    if (
        not person
        or person["kind"] != "person"
        or not person_resolved(person, parents.get(goal.person), user)
    ):
        raise ApprovalError(422, "assistant_person_unproven")
    if (
        not context
        or context["kind"] != "personnel_context"
        or context["data"]["person_id"] != person["data"]["person_id"]
    ):
        raise ApprovalError(422, "assistant_personnel_context_unproven")
    data = context["data"]
    if data["blockers"]:
        raise ApprovalError(409, "assistant_personnel_context_blocked")
    if not decision.candidate or not {goal.person, goal.context} <= set(
        decision.candidate.evidence
    ):
        raise ApprovalError(422, "assistant_personnel_evidence_required")
    request = dict(
        business_type=expected,
        target_person_id=data["person_id"],
        text=user["content"],
        proposed_effective_at=parse_time(goal.effective_text, user["content"], data["server_time"]),
        auto_execute=True,
    )
    old = next(
        (
            t
            for t in data["templates"]
            if t["department_id"] == data["department_id"]
            and t["job_role"] == (data["hr"] or {}).get("job_role")
        ),
        None,
    )
    new = None
    if expected == "role_change":
        if not goal.target_role_text or goal.target_role_text not in user["content"]:
            raise ApprovalError(422, "assistant_personnel_target_template_unproven")
        found = [t for t in data["templates"] if t["job_role"] == goal.target_role_text]
        if len(found) != 1 or not old:
            raise ApprovalError(409, "assistant_personnel_target_template_ambiguous_or_unreadable")
        new = found[0]
        request.update(target_department_id=new["department_id"], target_job_role=new["job_role"])
        if goal.operation == "temporary_access":
            expiry = parse_time(goal.expires_text, user["content"], data["server_time"])
            end = datetime.combine(
                datetime.fromisoformat(data["hr"]["employment_end"]).date(), time.max, LOCAL
            )
            if (
                not datetime.fromisoformat(request["proposed_effective_at"])
                < datetime.fromisoformat(expiry)
                <= end
            ):
                raise ApprovalError(409, "temporary_access_term_outside_current_hr_contract")
            request.update(temporary_access=True, access_expires_at=expiry)
    required, changes, suggestions = [], [], []
    for index, r in enumerate(data["resources"]):
        facts = r["facts"]
        selected = expected == "offboarding"
        if expected == "role_change" and goal.operation != "temporary_access":
            selected = (
                r["system"] == "code"
                and facts.get("repo_id", facts.get("id")) == old["repo_id"]
                and old["repo_id"] != new["repo_id"]
            ) or (
                r["system"] == "ticket"
                and facts.get("project_id") == old["project_id"]
                and old["project_id"] != new["project_id"]
            )
            if r["resource_type"] == "membership" and facts.get("repo_id") == new["repo_id"]:
                selected = facts.get("permission") != new["permission"]
        destination = (
            "transfer"
            if selected and r["requires_handover"]
            else "revoke"
            if selected and r["resource_type"] in {"membership", "user_binding"}
            else "retain"
        )
        if expected == "offboarding":
            if r["system"] == "identity" and r["resource_type"] in {"account", "mailbox"}:
                destination = "revoke"
            elif r["resource_type"] == "license":
                destination = "pending_disposal"
        changes.append(
            dict(
                system=r["system"],
                resource_id=r["resource_id"],
                version=r["version"],
                destination=destination,
                evidence=goal.context,
            )
        )
        if selected and r["requires_handover"]:
            required.append(index)
    choices = {v.resource_index: v.candidate_index for v in goal.handover}
    if len(choices) != len(goal.handover) or set(choices) != set(required):
        raise ApprovalError(409, "assistant_personnel_receiver_selection_required")
    for index, candidate_index in choices.items():
        r = data["resources"][index]
        if candidate_index >= len(r["candidates"]):
            raise ApprovalError(422, "assistant_personnel_receiver_unproven")
        candidate = r["candidates"][candidate_index]
        suggestions.append(
            dict(
                system=r["system"],
                resource_id=r["resource_id"],
                account_id=candidate["account_id"],
                person_id=candidate["person_id"],
                resource_version=r["version"],
                qualification_version=candidate["qualification_version"],
                evidence=goal.context,
            )
        )
    request["suggested_recipients"] = suggestions
    if new and not any(
        r["resource_type"] == "membership" and r["facts"].get("repo_id") == new["repo_id"]
        for r in data["resources"]
    ):
        changes.append(
            dict(
                system="code",
                resource_id=new["repo_id"],
                destination="grant",
                permission=new["permission"],
                template_version=new["version"],
                evidence=goal.context,
            )
        )
    elif goal.operation == "temporary_access":
        raise ApprovalError(409, "temporary_access_existing_independent_membership_preserved")
    request = AssistantPersonnelRequest.model_validate(request).model_dump(mode="json")
    return dict(
        request=request,
        changes=changes,
        templates=[old, new] if new else [],
        evidence=decision.candidate.evidence,
        snapshot_id=data["snapshot_id"],
        context_digest=digest(data),
        blockers=[],
        operation=goal.operation,
    )
