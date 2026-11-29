# 0032: Role-Only Personnel Confirmation

Date: 2026-10-30. Status: accepted for the bounded no-effect case; P6 completion is evidenced in `docs/p6-verification-2026-10-31.md`.

A same-department role transition whose trusted old/new templates name the same
repository, project and permission has no supplier effect to authorize. It still
requires current HR confirmation and an independent scoped manager's review of
the complete inventory. The persisted personnel request remains the business
record; an empty execution plan must not produce a synthetic tool receipt or a
claim that a tool executed. Completion changes only the versioned HR role fact
and records its event in the same PostgreSQL transaction.

At completion, recheck the HR/person/template bindings, current reviewer and
inventory scope. The template membership set and its versions must still match
the confirmed inventory. A permission or ownership change needs fresh planning;
the former review is not authorization to correct current supplier state.
The tenant lock serializes this final check with project-controlled supplier and
directory changes. A duplicate worker delivery observes the completed state and
cannot increment the HR version or append another completion.

New HR confirmations must agree with the business mode: offboarding requires
confirmed_departing; role_change requires confirmed_active. Historical facts,
hashes and receipts are not rewritten. Inconsistent pending confirmations stop
with an explicit conflict and can be reconfirmed before execution exists.

## Tradeoffs And Alternatives

The bounded role-only path avoids unnecessary permission writes but adds a
distinct no-effect completion branch. Creating a fake empty P2 stage or changing
a permission to its existing value was rejected because neither represents a
business effect. Automatically re-planning after an observed change was rejected
because the manager did not review that new evidence.

This no-effect branch does not authorize cross-department moves or new resources.
Those effects use the independently approved multi-scope contract in ADR 0034.

The HR mode check and no-effect same-scope completion are covered by six real
PostgreSQL/API/OPA integration cases. The exact local commands and broader P6
acceptance limits are recorded in `docs/p6-verification-2026-10-30.md`.
