"""HTTP preview over an authorized projection, never a tenant-wide snapshot."""

import asyncio

import httpx
from core.graph.business_changes import allowed_diff
from core.tools.grant import GrantError
from core.tools.payload import PlanCipher
from core.tools.preview_auth import checked_scope
from core.tools.provider_auth import _CurrentPolicy, _ReadConnection

from apps.mockcorp.domain import initial_state
from apps.mockcorp.preview import simulate
from apps.mockcorp.store import LogEntry, Outcome, PostgresStore, Reply


def authorized_preview(store, settings, signer, token, subject, plan):
    grant = signer.verify(token, subject, plan)
    if not isinstance(store, PostgresStore):
        # HTTP has no permissive in-memory mode. Offline simulators call the pure
        # function explicitly and cannot serve as authorization evidence.
        raise GrantError(503, "preview_directory_required")
    with store._connect() as conn, httpx.Client(trust_env=False) as client:
        scope = asyncio.run(
            checked_scope(
                _ReadConnection(conn),
                _CurrentPolicy(settings, client),
                subject,
                plan,
                grant.scope.department_id,
                grant.scope.projects[0]
                if grant.scope.ticket_ids and len(grant.scope.projects) == 1
                else None,
                onboarding_correction_id=grant.scope.onboarding_correction_id,
                procurement=grant.scope.procurement,
                cipher=PlanCipher(settings.execution_encryption_key.get_secret_value())
                if grant.scope.onboarding_correction_id
                else None,
            )
        )
        if scope != grant.scope:
            raise GrantError(403, "preview_scope_changed")
        signer.verify(token, subject, plan)
        # Only after every target has passed directory and policy checks do we
        # touch business state, selecting individual approved resources in SQL.
        state = initial_state(store.settings)
        state["balance_cents"] = 0
        state["code_seat_limit"] = len(plan.steps) + 1
        for collection, ids in (
            ("repos", scope.repos),
            ("projects", scope.projects),
            ("users", scope.retained_user_ids),
            ("mailboxes", scope.retained_mailbox_ids),
            ("orders", scope.retained_order_ids),
        ):
            for resource_id in ids:
                row = conn.execute(
                    "SELECT state->%s->%s FROM mockcorp_state WHERE tenant=%s",
                    (collection, resource_id, subject.tenant),
                ).fetchone()
                if not row or row[0] is None:
                    raise GrantError(403, "preview_scope_forbidden")
                state[collection][resource_id] = row[0]
        if scope.retained_order_ids:
            rows = conn.execute(
                "SELECT e.key,e.value FROM mockcorp_state s CROSS JOIN LATERAL "
                "jsonb_each(s.state->'seats') e WHERE s.tenant=%s "
                "AND e.value->>'order_id'=ANY(%s)",
                (subject.tenant, scope.retained_order_ids),
            ).fetchall()
            state["seats"] = dict(rows)
        if scope.ticket_ids:
            rows = conn.execute(
                "SELECT e.key,e.value FROM mockcorp_state m "
                "CROSS JOIN LATERAL jsonb_each(m.state->'tickets') e "
                "WHERE m.tenant=%s AND e.key=ANY(%s) "
                "AND e.value->>'project_id'=ANY(%s)",
                (subject.tenant, scope.ticket_ids, scope.projects),
            ).fetchall()
            if {r[0] for r in rows} != set(scope.ticket_ids):
                raise GrantError(403, "preview_scope_forbidden")
            state["tickets"] = dict(rows)
        if scope.financial_feedback and any(
            step.operation == "money.create_order" for step in plan.steps
        ):
            row = conn.execute(
                "SELECT state->'balance_cents' FROM mockcorp_state WHERE tenant=%s",
                (subject.tenant,),
            ).fetchone()
            if not row or type(row[0]) is not int:
                raise GrantError(503, "preview_financial_state_unavailable")
            state["balance_cents"] = row[0]
        quote_secret = (
            store.settings.provider_grant_secret.get_secret_value()
            or settings.provider_grant_secret.get_secret_value()
        )
        body = simulate(
            state,
            plan,
            restricted=True,
            financial_feedback=scope.financial_feedback,
            quote_secret=quote_secret,
            quote_tenant=subject.tenant,
        )
        # The existing dry-run operation log records attempts; it is neither a
        # business write nor a formal idempotency receipt. No transact/full read.
        store._write_log(
            conn,
            subject.tenant,
            None,
            Outcome(Reply(200, body), log=LogEntry(dry_run=True)),
            operation="plan.preview",
            actor=subject.id,
        )
        return {
            **body,
            "business_diff": [
                {
                    "step_id": item["step_id"],
                    "status": item["status"],
                    "diff": allowed_diff(item.get("diff")),
                }
                for item in body["steps"]
            ],
            "steps": [
                {key: item[key] for key in ("step_id", "status", "code") if key in item}
                for item in body["steps"]
            ],
        }
