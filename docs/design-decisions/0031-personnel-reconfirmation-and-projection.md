# 0031: Personnel Reconfirmation And Recoverable Projection

Date: 2026-10-30. Status: accepted; cross-scope role-change extension is defined in ADR 0034.

HR reconfirmation before an execution request exists creates a new personnel
version. Each preparation binds its case ID to that confirmed version. Earlier
cases and inventory snapshots are retained unchanged. Recipient reassignment
increments the version, invalidates current acceptances and manager review, and
records acceptance events using that assignment version. An identical acceptance
retry in one version remains idempotent. Once execution exists, the intake cannot
be reconfirmed in place; the existing P4 stopped-source replan boundary applies.

Personnel status is a projection of the committed P2 request, supplier effects
and worker result. Updating this projection and appending its event form one
PostgreSQL transaction. The stable event identity includes committed status,
gate, effect count and failure reason, so a later confirmed effect is not hidden
by an earlier event with the same request status.

The PostgreSQL due scan repairs missing projections independently of Redis or
the browser. A worker can commit the terminal P2 state and exit before updating
the personnel view; the next scan must still project it. This repair does not
invoke tools, reopen approvals, renew grants, modify receipts or infer success
without evidence. It cannot restore formally departed or expired access.

No historical plan hashes, receipts, snapshots or audit events are rewritten.
No new schema is required: immutable case IDs and existing event uniqueness
already express the version and projection identities.

## Tradeoffs And Alternatives

Reconfirmation retains earlier cases instead of overwriting them, increasing
historical storage. Rejecting a concurrent mutation with a retryable conflict
keeps remote inventory outside a long SQL transaction; silently accepting the
mutation while preparation uses stale facts was rejected. Bounded PostgreSQL
projection scans add reads, but work even when Redis has lost its wake-up.
Relying on a browser refresh or replaying completed supplier writes was rejected.
The current case version still cannot authorize a new scope. ADR 0034 adds fresh HR
confirmation and department reviews for stopped-transfer replanning; those reviews bind
the new case and do not weaken this projection or historical-record boundary.
