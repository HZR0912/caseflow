# ADR-0033: P6 Cross-Department Role Confirmation

Status: Accepted for the confirmation and projection contract. Its original execution limit was superseded by ADR 0034, whose full local acceptance evidence is in `docs/p6-verification-2026-10-31.md`.

## Context

P6 role changes already bind old and target job templates to an HR record version. The prior flow rejected different departments before both departments could review the same frozen inventory and plan. A source manager's approval must not authorize access in a target department.

## Decision

For a cross-department role change, the preparation record stores independent source and destination department reviews. Each review binds the active department lead identity, current template binding, department, and inventory-derived preparation digest. The reviewers must be distinct and independent of the requester and target employee. Existing policy and execution gates remain in force; these reviews do not grant asset write authority.

The organization directory and HR job role move only after the approved lifecycle execution succeeds. The projection binds the destination department's unique active lead and organization version. A changed directory or manager blocks the final projection transaction. Same-department changes keep the existing single independent handover review.

The records use the existing versioned `personnel_requests.preparation` JSON and event log, so no schema migration is required. No historical approval plan, hash, receipt, or policy citation is rewritten.

## Boundary

At this decision's original implementation, the asset inventory and constrained execution authorization bound one source department and therefore blocked destination writes. ADR 0034 supersedes that limit with explicit per-resource source/destination bindings, distinct reviews, a narrow new-member operation, and gateway plus supplier revalidation. It does not broaden the service identity or bypass supplier checks.

## Consequences

- The API exposes explicit source and destination review actions.
- Current templates, directory version, and reviewers are revalidated before execution and final projection.
- A cross-department role change must not be reported complete when destination resources cannot be authorized.
- P7 admission remains blocked until cross-department and same-department new-resource execution and failure recovery pass real integration and browser acceptance.
