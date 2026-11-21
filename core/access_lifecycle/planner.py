"""One deterministic planner; modes select scope/policy, never an executor."""

from core.access_lifecycle.contracts import Disposition
from core.assets.contracts import SYSTEMS
from core.graph.contracts import Plan, PlanStep


def build(case, request, snapshot, scope, *, source_keys=frozenset(), completed=frozenset()):
    dispositions, steps, issues = [], [], []
    selected = {r.key() for r in case.scope.resources}
    retained = {r.key() for r in case.scope.retain}
    recipients = {r.key(): r.account_id for r in request.recipient_mapping}
    identities = {}
    for system in SYSTEMS:
        identities[system] = {
            a["identity_user_id"]: a["external_id"] for a in scope.systems[system].accounts
        }
        values = scope.systems[system].accounts
        if len(identities[system]) != len(values):
            issues.append("duplicate_account_binding:" + system)
    if case.mode == "offboarding" and any(
        uid not in identities["identity"]
        for system in ("code", "ticket", "money")
        for uid in identities[system]
    ):
        issues.append("identity_mapping_missing_for_linked_account")
    for system in SYSTEMS:
        inventory = snapshot.systems.get(system)
        own = scope.systems[system]
        if not inventory or not inventory.complete or inventory.unknown_reasons:
            issues.append("incomplete_snapshot:" + system)
            dispositions.append(
                Disposition(
                    system=system,
                    resource_id="coverage",
                    discovery="unknown",
                    destination="blocked",
                    reason="inventory_incomplete_or_external_dependency",
                )
            )
        elif own.mapping_status == "confirmed_none":
            dispositions.append(
                Disposition(
                    system=system,
                    resource_id="coverage",
                    discovery="confirmed_absent",
                    destination="retain",
                    reason="confirmed_no_account",
                )
            )
        if not inventory:
            continue
        for r in inventory.items:
            key, facts = system + "/" + r.id, r.facts
            d = Disposition(
                system=system,
                resource_id=r.id,
                discovery="protected"
                if r.protected
                else "unknown"
                if r.unknown_reasons
                else "discovered",
                destination="retain",
                reason="historical_or_shared_resource",
            )
            dispositions.append(d)
            if key in completed:
                d.reason = "confirmed_previous_effect"
                continue
            relevant = case.mode == "offboarding" or key in selected
            if key in retained or not relevant:
                d.reason = "preexisting_or_common_permission"
                continue
            if r.protected or r.unknown_reasons:
                d.discovery = "protected" if r.protected else "unknown"
                d.destination, d.reason = "blocked", "protected_service_or_unknown_resource"
                issues.append(d.reason + ":" + key)
                continue
            if case.mode == "onboarding_rollback" and key not in source_keys:
                d.destination, d.reason = "blocked", "resource_not_created_by_source_receipt"
                issues.append(d.reason + ":" + key)
                continue
            op, source = None, None
            if r.resource_type == "repository":
                owners = set(facts.get("owner_account_ids", []))
                own_owners = owners & {a["external_id"] for a in own.accounts}
                if not owners or not facts.get("ownership_complete"):
                    d.destination, d.reason = "blocked", "repository_without_confirmed_owner"
                elif len(own_owners) > 1:
                    d.destination, d.reason = "blocked", "multiple_target_owners_require_replan"
                elif own_owners:
                    op, source = "code.transfer_owner", next(iter(own_owners))
            elif r.resource_type == "ticket" and facts.get("unfinished"):
                op = "ticket.transfer_assignee"
                source = identities[system].get(facts.get("assignee_id"))
            elif r.resource_type == "membership":
                op = "code.revoke_member"
                source = identities[system].get(facts.get("user_id"))
            elif r.resource_type == "user_binding" and facts.get("active"):
                op = "money.unbind_seat"
                source = identities[system].get(facts.get("user_id"))
            elif r.resource_type == "license":
                d.destination, d.reason = (
                    "pending_disposal",
                    "subscription_requires_separate_action",
                )
                d.actual = {**facts, "refund_confirmed": False}
            elif (
                r.resource_type == "account"
                and system == "identity"
                and (
                    facts.get("active")
                    or any(s.get("status") == "active" for s in facts.get("sessions", []))
                    or any(
                        m.resource_type == "mailbox"
                        and m.facts.get("active")
                        and m.facts.get("user_id") == facts["external_id"]
                        for m in inventory.items
                    )
                )
            ):
                if case.mode in {"offboarding", "onboarding_rollback"}:
                    op, source = "identity.soft_disable", facts["external_id"]
                else:
                    d.reason = "mode_preserves_login"
            elif r.resource_type == "mailbox" and case.mode in {
                "offboarding",
                "onboarding_rollback",
            }:
                if case.mode == "offboarding" or "identity/account:" + facts["user_id"] in selected:
                    d.destination, d.reason = "revoke", "disabled_with_identity"
                else:
                    d.destination, d.reason = (
                        "blocked",
                        "mailbox_only_rollback_requires_manual_disposal",
                    )
            elif r.resource_type == "account" and system != "identity":
                d.reason = "account_record_retained_entitlements_revoked"
            if op:
                args = dict(
                    snapshot_id=snapshot.id,
                    person_id=case.subject_id,
                    resource_id=r.id,
                    expected_version=r.version,
                    source_account_id=source,
                )
                if op in {"code.transfer_owner", "ticket.transfer_assignee"}:
                    if key not in recipients:
                        d.destination, d.reason = "blocked", "qualified_recipient_required"
                    else:
                        args["receiver_account_id"] = recipients[key]
                if not source:
                    d.destination, d.reason = "blocked", "source_binding_ambiguous"
                if d.destination != "blocked":
                    d.step_id = "lifecycle_" + str(len(steps))
                    d.destination = "transfer" if "receiver_account_id" in args else "revoke"
                    d.reason = op
                    steps.append(
                        PlanStep(
                            id=d.step_id,
                            operation=op,
                            arguments=args,
                            risk="high",
                            reversibility="compensable",
                            rollback="independently_approved_difference_restore",
                        )
                    )
            if d.destination == "blocked":
                issues.append(d.reason + ":" + key)
    seen = {d.key() for d in dispositions}
    issues.extend(
        "selected_resource_not_observed:" + k for k in sorted(selected - seen - completed)
    )
    issues.extend("recipient_resource_not_observed:" + k for k in sorted(recipients.keys() - seen))
    handovers = [
        s.id for s in steps if s.operation in {"code.transfer_owner", "ticket.transfer_assignee"}
    ]
    owner_transfers = {
        s.arguments["resource_id"] for s in steps if s.operation == "code.transfer_owner"
    }
    code_resources = {r.id: r for r in snapshot.systems["code"].items}
    for step in steps:
        if step.operation == "code.revoke_member":
            membership = code_resources[step.arguments["resource_id"]]
            repository = code_resources.get("repository:" + membership.facts["repo_id"])
            if not repository or (
                step.arguments["source_account_id"] in repository.facts.get("owner_account_ids", [])
                and repository.id not in owner_transfers
            ):
                issues.append("owner_transfer_required_before_revoke:" + membership.id)
    revokes = [s.id for s in steps if s.operation in {"code.revoke_member", "money.unbind_seat"}]
    for step in steps:
        if step.id in revokes:
            step.depends_on = handovers.copy()
        elif step.operation == "identity.soft_disable":
            step.depends_on = handovers + revokes
    if len(steps) > 40:
        issues.append("lifecycle_plan_budget_exceeded")
    return (
        dispositions,
        (Plan(steps=steps) if steps and len(steps) <= 40 else None),
        sorted(set(issues)),
    )
