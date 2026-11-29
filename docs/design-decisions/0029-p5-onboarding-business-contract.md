# ADR-0029: HR-Bound Onboarding Requests and Effective-Time Execution

Status: accepted for the P5 increment

P5 onboarding submissions name target people by stable `org_members.id`. The API resolves
each target through a versioned, HR-confirmed personnel record and an active
department/job template. Both natural-language and form entries select an existing
confirmed record by stable ID within the caller's scope. Names in the text cannot override
that selection. A request form cannot create a person or choose an external account name
as authority.

The requester's identity comes from server authentication. Department, job role, account
handle, resource IDs, HR confirmation version and template version are server-resolved and
frozen in the submitted snapshot. Existing Identity usernames cause an explicit conflict;
this increment does not silently take over or recreate an existing account. Prior P0-P4
snapshots and hashes remain unchanged and readable.

The published policy adds `access-control@2026.3`, effective October 30, 2026, for
HR/template evidence, automatic stages, timing and receipt-scoped rollback. Earlier
policy documents and frozen citations remain immutable. An intern-only identity retains
the existing OPA denial for request creation; this increment does not broaden that role.

P5 reuses the existing LangGraph/checkpointer, approval gate rows, PostgreSQL jobs, worker,
MCP gateway and MockCorp receipts. HR facts must already be confirmed. The first gate
(`foundation`) is the independent department-lead decision and executes only ordinary
steps. A second `access` gate exists only when the frozen plan includes a high-risk grant;
it uses the security capability and contains only those steps. P7-bound paid operations
remain rejected.

Employment start is converted from the HR date at 09:00 Asia/Shanghai to UTC and persisted
as `effective_at`. Approval may occur earlier, but the durable job parks until that instant.
Temporary code access is recorded from a successful step receipt with its source request,
actor, policy version and HR-confirmed end date. P6 owns expiry execution.

This ADR does not claim a full HRIS, real SaaS account reuse, cross-provider transaction,
or the complete P4 rollback orchestrator for every external residual.

## Compatibility and cost

The common `RequestEnvelope` has no onboarding facts. The existing `PlanningRequest`
import remains its strict onboarding subtype, and `MemorySelection` remains re-exported.
Default discriminator/empty new fields are omitted from serialization. Legacy plans keep
their ticket dependency and warnings; only trusted P5 planning makes ordinary tickets
independent of the high-risk access gate. No historical snapshot or hash is rewritten.

Existing usernames or mapped identities are explicit reconciliation conflicts. Safe reuse
of a prior SaaS identity is deferred rather than inferring ownership from its name.
The trade-off is additional HR/template administration and conservative blocking when
facts or authority change while waiting. An arbitrary untyped facts bag and silent account
takeover were rejected because they would make later business routing/authorization ambiguous.

Rollback preparation is a new independently authorized P4 case. It requires current
in-scope HR/security authority, verified original creation receipts and complete inventory;
execution uses new approvals and grants. Forward grants never authorize reverse writes.
Unmapped systems remain unknown and unsupported ticket deletion remains manual.

Revisit when P6 consumes expiry records, P7 introduces paid onboarding, or a real HRIS/SaaS
adapter can prove account reuse and authoritative negative inventory evidence. See
`../p5-onboarding-contract.md` for the current scope and the verification report for evidence.

Final P5 admission limits new requests to one target person. This keeps a delegated
employee's progress readable without exposing another target's HR record or effects.
Legacy batch snapshots retain their original workflow. First-registration writers hold
a tenant/person or tenant/template transaction lock before their optimistic-version
check, and execution rechecks frozen HR fields as well as their version. Neither a
concurrent version-1 overwrite nor a same-version anomalous external change is authority.

An independently approved rollback reports its receipt-proved completion back to the
P5 source with a deduplicated business event in the reverse completion transaction.
The source applicant sees a minimal `related_rollbacks` projection through the original
read authorization. Forward journals, hashes and stopped status are not rewritten to
pretend the forward execution succeeded or that account deactivation deleted it.
