# 0030: Personnel Intake And Versioned Expiry

Date: 2026-10-30. Status: accepted; final P6 implementation and evidence are in `docs/p6-verification-2026-10-31.md`.

P6 stores a personnel intake independently of the P4 execution request. Its requester,
target, trusted directory department, HR confirmation, recipients and their acceptance
are separate facts. The intake is not an execution grant. A current, scoped specialist
with complete four-system read authority prepares the existing P4 plan. Its identity
is retained as the execution authorization source; the departing employee's token is
never persisted or used by the worker. Missing qualified specialists block assignment.

Worker inventory uses the existing signed inventory contract with an explicit,
case-bound service delegation. Only the configured system executor may transport it;
the supplier independently reloads the current specialist and confirmed intake.
Neither service transport nor HR confirmation confers finance or security authority.
No balance endpoint or arbitrary Plan read capability is introduced.

The user's bounded automatic intent, HR confirmation and receiver acceptance precede
P4 preparation. P4's frozen plans, distinct current approvers, MCP gateway/provider
checks, original idempotency keys, receipts, fences and restoration restrictions remain
authoritative. P6 target and original requester cannot approve their own case. Future
cases are parked durably and inventoried when effective; no expired approval is renewed.

Temporary access keeps grant_id, grant_version, original successful receipt and exact
member instance (ID, generation, revision and before state). Future expiry requires an
explicit scoped security authorization. Renewal increments the version and invalidates
the old task. Renewal and the actual provider effect serialize on the existing tenant
transaction lock, then the grant row. Expiry rechecks that binding inside the effect
transaction. Old NULL evidence requires reconciliation; it never gains an exemption.
Expiry affects one member, never the Identity account or unrelated permissions.

Personnel events and scheduling intent commit with their state in PostgreSQL. Redis
is only a wake-up. The existing worker scans due personnel intents as well as execution
jobs. Crashes between preparation and linking recover by a deterministic request ID;
successful effects remain facts, including on a blocked or cancelled case.

Role changes preserve common and unrelated access and use explicit differences. Source
approval does not imply destination authorization. ADR 0034 extends this original
bounded intake with independently reviewed source/destination scopes, exact new-resource
grants, handover, and receipt-bound recovery. Formal exit/expiry never automatically
restores access.

No historical plan, receipt, hash or audit chain is rewritten. Migration 0020 adds
P6 state and grant version metadata. Historical grants lacking binding stay pending
verification until their successful receipt and current instance can be proved.

Migration 0021 permits only the exact approved before/after membership change through
the existing fence; it is not a general fence bypass. Migration 0022 makes the new
personnel directory foreign key deferred, matching the existing transactional directory
replacement API. Removing a referenced person remains forbidden at transaction commit.
Renewal cannot extend beyond the current confirmed HR employment end in Asia/Shanghai.

## Tradeoffs And Alternatives

Reusing a specialist's current scoped authorization requires a qualified assignee and
may block when finance/security duties are split. This is explicit pending assignment,
not a reason to grant the service or HR unrestricted permissions. The alternative of
persisting an employee bearer or impersonating admin was rejected.

Versioned expiry intentionally stops on changed HR evidence, mapping, protection or
membership state. It may need fresh authorized planning after a legitimate change;
blindly deleting whatever currently has the same repository/user pair was rejected.

The same-department, same-resource adjustment was the original bounded subset. The
cross-department and new-resource authorization sets were later completed through ADR
0034, including separate destination confirmation and current supplier-side checks.
The final scope and remaining external-vendor boundary are recorded in the P6 report.
