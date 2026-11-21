"""Versioned, receipt-bound single-permission expiry on the shared executor."""

from datetime import UTC, datetime, time
from zoneinfo import ZoneInfo

from psycopg.types.json import Jsonb

from core.access_lifecycle import personnel
from core.assets.accounts import qualified_account
from core.assets.registry import lock
from core.errors import ApprovalError
from core.tools.preview_auth import digest


async def grant_row(conn, subject, grant_id):
    row = await (
        await conn.execute(
            "SELECT * FROM onboarding_temporary_grants WHERE tenant=%s AND id=%s FOR UPDATE",
            (subject.tenant, grant_id),
        )
    ).fetchone()
    if not row:
        raise ApprovalError(404, "temporary_grant_not_found")
    return row


async def binding(conn, service, row):
    """Legacy NULLs require original creation proof and an untouched live instance."""
    from apps.mockcorp.preview import SCHEMAS

    from core.graph.contracts import Ref
    from core.tools.execution import idempotency_key

    person = await (
        await conn.execute(
            "SELECT department_id FROM org_members WHERE tenant=%s AND id=%s",
            (row["tenant"], row["person_id"]),
        )
    ).fetchone()
    if not person:
        raise ApprovalError(409, "expiry_person_mapping_changed")
    account = await qualified_account(
        conn,
        row["tenant"],
        row["system"],
        row["external_account_id"],
        person["department_id"],
        allow_departed=True,
    )
    if account["person_id"] != row["person_id"]:
        raise ApprovalError(409, "expiry_person_mapping_changed")

    source = await (
        await conn.execute(
            "SELECT * FROM approval_requests WHERE id=%s AND tenant=%s",
            (row["request_id"], row["tenant"]),
        )
    ).fetchone()
    receipt = await (
        await conn.execute(
            "SELECT * FROM mockcorp_receipts WHERE tenant=%s AND key=%s",
            (row["tenant"], row["source_receipt_key"]),
        )
    ).fetchone()
    if (
        source
        and receipt
        and row["operation"]
        in {"code.grant_member", "code.adjust_permission", "code.restore_asset"}
    ):
        from core.assets.evidence import successful_effect

        effect, args = await successful_effect(
            conn, service.cipher, row["tenant"], row["source_receipt_key"]
        )
        change = next(
            (c for c in effect["changes"] if c["collection"] == "members" and c["after"]), None
        )
        current = await (
            await conn.execute(
                "SELECT s.state->'members'->%s AS value,v.generation,v.version,v.deleted "
                "FROM mockcorp_state s JOIN mockcorp_resource_versions v ON v.tenant=s.tenant "
                "AND v.collection='members' AND v.resource_id=%s WHERE s.tenant=%s",
                (change["id"] if change else "", change["id"] if change else "", row["tenant"]),
            )
        ).fetchone()
        if (
            not change
            or not current
            or current["deleted"]
            or current["value"] != change["after"]
            or current["version"] != change["after_revision"]
            or args["person_id"] != row["person_id"]
            or args["source_account_id"] != row["external_account_id"]
            or change["after"]["repo_id"] != row["resource_id"]
        ):
            raise ApprovalError(409, "expiry_member_instance_unconfirmed")
        bound = {
            "member_id": change["id"],
            "state": current["value"],
            **{k: current[k] for k in ("generation", "version", "deleted")},
        }
        if bound != row["member_binding"]:
            raise ApprovalError(409, "expiry_member_instance_unconfirmed")
        return bound
    if (
        not source
        or not receipt
        or receipt["status_code"] not in {200, 201}
        or row["operation"] not in {"code.invite_member", "code.grant_member", "money.bind_seat"}
    ):
        raise ApprovalError(409, "expiry_source_receipt_unconfirmed")
    plan = service.cipher.open(source["execution_payload"], row["tenant"], source["id"])
    step = next((s for s in plan.steps if s.id == row["step_id"]), None)
    run = await (
        await conn.execute(
            "SELECT journal FROM execution_runs WHERE request_id=%s", (source["id"],)
        )
    ).fetchone()
    outputs = {
        s["step_id"]: s["result"]
        for s in (run or {}).get("journal", {}).get("steps", [])
        if s.get("status") == "succeeded" and s.get("result")
    }
    try:
        monetary = row["system"] == "money"
        collection = "seats" if monetary else "members"
        args = (
            SCHEMAS[step.operation]
            .model_validate(
                {
                    k: outputs[v.step][v.field] if isinstance(v, Ref) else v
                    for k, v in step.arguments.items()
                }
            )
            .model_dump(mode="json")
        )
        if (
            step.operation != row["operation"]
            or args["order_id" if monetary else "repo_id"] != row["resource_id"]
            or args.get("user_id", args.get("source_account_id")) != row["external_account_id"]
            or receipt["fingerprint"] != digest({"operation": step.operation, "payload": args})
            or idempotency_key(row["tenant"], source["id"], source["plan_hash"], step, args)
            != row["source_receipt_key"]
        ):
            raise ValueError("binding")
        mid = receipt["response"]["result"]["id"]
        created = next(
            d["after"]
            for d in receipt["response"]["diff"]
            if d["collection"] == collection and d["id"] == mid and d["before"] is None
        )
        version = await (
            await conn.execute(
                "SELECT generation,version,deleted FROM mockcorp_resource_versions "
                "WHERE tenant=%s AND collection=%s AND resource_id=%s",
                (row["tenant"], collection, mid),
            )
        ).fetchone()
        state = await (
            await conn.execute(
                "SELECT state->%s->%s AS value FROM mockcorp_state WHERE tenant=%s",
                (collection, mid, row["tenant"]),
            )
        ).fetchone()
        if (
            not version
            or version["deleted"]
            or version["version"] != 1
            or state["value"] != created
        ):
            raise ValueError("instance_changed")
        bound = {"member_id": mid, "state": created, **dict(version)}
        if monetary:
            bound["collection"] = "seats"
        if row["member_binding"] and row["member_binding"] != bound:
            raise ValueError("binding_changed")
        return bound
    except (AttributeError, KeyError, StopIteration, ValueError) as exc:
        raise ApprovalError(409, "expiry_member_instance_unconfirmed") from exc


async def authorize(service, subject, grant_id, version):
    async with service.connection() as conn, conn.transaction():
        await lock(conn, subject.tenant)
        row = await grant_row(conn, subject, grant_id)
        member = await personnel.target(conn, subject, row["person_id"])
        await personnel.permit(conn, service, subject, member, "personnel.expiry_authorize")
        if subject.id == row["person_id"]:
            raise ApprovalError(403, "expiry_independent_authority_required")
        if row["grant_version"] != version or row["status"] != "active":
            raise ApprovalError(409, "temporary_grant_version_changed")
        bound = await binding(conn, service, row)
        hr = await (
            await conn.execute(
                "SELECT version,employment_end,status,job_role FROM hr_personnel_records "
                "WHERE tenant=%s AND person_id=%s",
                (row["tenant"], row["person_id"]),
            )
        ).fetchone()
        if not hr or hr["status"] != "confirmed":
            raise ApprovalError(409, "expiry_personnel_confirmation_required")
        authorization = {
            "actor": subject.id,
            "subject_digest": digest(subject.model_dump(mode="json")),
            "grant_id": grant_id,
            "grant_version": version,
            "expires_at": row["expires_at"].isoformat(),
            "member_binding": bound,
            "source_receipt_key": row["source_receipt_key"],
            "hr_record": {**dict(hr), "employment_end": hr["employment_end"].isoformat()},
        }
        await conn.execute(
            "UPDATE onboarding_temporary_grants SET member_binding=%s,expiry_authorization=%s "
            "WHERE id=%s",
            (Jsonb(bound), Jsonb(authorization), grant_id),
        )
        await service.audit.append(
            conn,
            subject.tenant,
            "user:" + subject.id,
            "personnel.expiry_authorized",
            {"grant_id": grant_id, "grant_version": version, "member_id": bound["member_id"]},
            request_id=row["request_id"],
        )
    return {
        "grant_id": grant_id,
        "grant_version": version,
        "status": "scheduled",
        "expires_at": row["expires_at"],
    }


async def renew(service, subject, grant_id, body):
    async with service.connection() as conn, conn.transaction():
        await lock(conn, subject.tenant)
        row = await grant_row(conn, subject, grant_id)
        member = await personnel.target(conn, subject, row["person_id"])
        await personnel.permit(conn, service, subject, member, "personnel.expiry_authorize")
        if subject.id == row["person_id"]:
            raise ApprovalError(403, "expiry_independent_authority_required")
        hr = await (
            await conn.execute(
                "SELECT status,employment_end FROM hr_personnel_records "
                "WHERE tenant=%s AND person_id=%s FOR SHARE",
                (row["tenant"], row["person_id"]),
            )
        ).fetchone()
        if (
            not hr
            or hr["status"] != "confirmed"
            or body.expires_at
            > datetime.combine(
                hr["employment_end"],
                time.max,
                ZoneInfo("Asia/Shanghai"),
            ).astimezone(UTC)
        ):
            raise ApprovalError(409, "grant_renewal_requires_current_hr_term")
        if (
            row["grant_version"] != body.expected_version
            or row["status"] != "active"
            or body.expires_at <= datetime.now(UTC)
            or body.expires_at <= row["expires_at"]
        ):
            raise ApprovalError(409, "temporary_grant_not_renewable")
        await binding(conn, service, row)
        await conn.execute(
            "UPDATE onboarding_temporary_grants SET grant_version=grant_version+1,expires_at=%s,"
            "expiry_authorization=NULL,expiry_request_id=NULL WHERE id=%s",
            (body.expires_at, grant_id),
        )
        if row["expiry_request_id"]:
            await conn.execute(
                "UPDATE personnel_requests SET status='superseded',reason='grant_version_changed',"
                "updated_at=now() WHERE id=%s",
                (row["expiry_request_id"],),
            )
        await service.audit.append(
            conn,
            subject.tenant,
            "user:" + subject.id,
            "personnel.grant_renewed",
            {
                "grant_id": grant_id,
                "grant_version": body.expected_version + 1,
                "reason": body.reason,
            },
            request_id=row["request_id"],
        )
    return {
        "grant_id": grant_id,
        "grant_version": body.expected_version + 1,
        "expires_at": body.expires_at,
        "expiry_authorization_required": True,
    }


async def scan(jobs):
    service = jobs.approvals
    async with service.connection() as conn:
        rows = await (
            await conn.execute(
                "SELECT id,tenant FROM onboarding_temporary_grants WHERE status='active' "
                "AND expires_at<=now() AND expiry_authorization IS NOT NULL "
                "AND expiry_request_id IS NULL ORDER BY expires_at,id LIMIT 50",
            )
        ).fetchall()
    for item in rows:
        async with service.connection() as conn, conn.transaction():
            await lock(conn, item["tenant"])
            row = await (
                await conn.execute(
                    "SELECT * FROM onboarding_temporary_grants WHERE id=%s FOR UPDATE",
                    (item["id"],),
                )
            ).fetchone()
            if (
                row["expiry_request_id"]
                or row["status"] != "active"
                or row["expires_at"] > datetime.now(UTC)
            ):
                continue
            authorization = row["expiry_authorization"]
            if not authorization or authorization["grant_version"] != row["grant_version"]:
                continue
            member = await (
                await conn.execute(
                    "SELECT * FROM org_members WHERE tenant=%s AND id=%s",
                    (row["tenant"], row["person_id"]),
                )
            ).fetchone()
            request_id = personnel.stable_id(f"expiry:{row['id']}:{row['grant_version']}")
            source = await (
                await conn.execute(
                    "SELECT requester FROM approval_requests WHERE id=%s", (row["request_id"],)
                )
            ).fetchone()
            confirmation = {
                "actor": authorization["actor"],
                "subject_digest": authorization["subject_digest"],
                "person": dict(member),
                "effective_at": row["expires_at"].isoformat(),
            }
            facts = {
                "grant_id": row["id"],
                "grant_version": row["grant_version"],
                "resources": [
                    {
                        "system": row["system"],
                        "resource_id": (
                            "user_binding:" if row["system"] == "money" else "membership:"
                        )
                        + row["member_binding"]["member_id"],
                    }
                ],
            }
            await conn.execute(
                "INSERT INTO personnel_requests(id,tenant,requester,person_id,department_id,mode,"
                "facts,hr_confirmation,status) VALUES(%s,%s,%s,%s,%s,'expiry',%s,%s,'queued') "
                "ON CONFLICT(id) DO NOTHING",
                (
                    request_id,
                    row["tenant"],
                    source["requester"],
                    row["person_id"],
                    member["department_id"],
                    Jsonb(facts),
                    Jsonb(confirmation),
                ),
            )
            await conn.execute(
                "UPDATE onboarding_temporary_grants SET expiry_request_id=%s WHERE id=%s",
                (request_id, row["id"]),
            )


async def verify(conn, service, row):
    if row["mode"] != "expiry":
        return
    grant = await (
        await conn.execute(
            "SELECT * FROM onboarding_temporary_grants WHERE tenant=%s AND id=%s",
            (row["tenant"], row["facts"]["grant_id"]),
        )
    ).fetchone()
    if (
        not grant
        or grant["status"] not in {"active", "expired"}
        or grant["grant_version"] != row["facts"]["grant_version"]
        or grant["expiry_request_id"] != row["id"]
        or not grant["expiry_authorization"]
        or grant["expires_at"] > datetime.now(UTC)
    ):
        raise ApprovalError(409, "expiry_grant_superseded_or_inactive")
    hr = await (
        await conn.execute(
            "SELECT version,employment_end,status,job_role FROM hr_personnel_records "
            "WHERE tenant=%s AND person_id=%s",
            (row["tenant"], row["person_id"]),
        )
    ).fetchone()
    if not hr or {**dict(hr), "employment_end": hr["employment_end"].isoformat()} != grant[
        "expiry_authorization"
    ].get("hr_record"):
        raise ApprovalError(409, "expiry_personnel_version_changed_replan_required")
    if grant["status"] == "expired":
        from core.assets.evidence import successful_effect

        effects = await (
            await conn.execute(
                "SELECT receipt_key FROM mockcorp_asset_effects WHERE tenant=%s AND request_id=%s",
                (
                    row["tenant"],
                    row["execution_id"] or personnel.stable_id("execution:" + row["id"]),
                ),
            )
        ).fetchall()
        if len(effects) != 1:
            raise ApprovalError(409, "expiry_committed_effect_unconfirmed")
        effect, original = await successful_effect(
            conn, service.cipher, row["tenant"], effects[0]["receipt_key"]
        )
        member = grant["member_binding"]
        monetary = grant["system"] == "money"
        if (
            effect["operation"] != ("money.unbind_seat" if monetary else "code.revoke_member")
            or original["source_account_id"] != grant["external_account_id"]
            or effect["resource_id"]
            != ("user_binding:" if monetary else "membership:") + member["member_id"]
            or not any(
                c["collection"] == ("seats" if monetary else "members")
                and c["id"] == member["member_id"]
                and c["before"] == member["state"]
                and (
                    c["after"] == {**member["state"], "active": False}
                    if monetary
                    else c["after"] is None
                )
                for c in effect["changes"]
            )
        ):
            raise ApprovalError(409, "expiry_committed_effect_unconfirmed")
        return
    await binding(conn, service, grant)


async def approve_execution(service, row, execution):
    from core.graph.approval import ApprovalDecision

    if row["mode"] != "expiry":
        return
    authority = service.current_subject(row["hr_confirmation"]["actor"], row["tenant"])
    await service.decide(
        execution["id"],
        ApprovalDecision(
            decision="approve",
            reason="Previously approved bounded expiry of original grant",
            plan_hash=execution["plan_hash"],
            gate_id="access",
            operation_id=personnel.stable_id("expiry-decision:" + row["id"]),
        ),
        authority,
    )


async def list_grants(service, subject):
    items = []
    async with service.connection() as conn:
        await personnel.target(conn, subject, subject.id)
        rows = await (
            await conn.execute(
                "SELECT id,tenant,person_id,system,resource_id,external_account_id,"
                "grant_version,expires_at,"
                "status,expiry_authorization,expiry_request_id FROM onboarding_temporary_grants "
                "WHERE tenant=%s ORDER BY id",
                (subject.tenant,),
            )
        ).fetchall()
        for row in rows:
            try:
                member = await personnel.target(conn, subject, row["person_id"])
                await personnel.permit(conn, service, subject, member, "personnel.read")
            except ApprovalError as exc:
                if exc.status != 403:
                    raise
                continue
            can_authorize = False
            if row["status"] == "active" and subject.id != row["person_id"]:
                try:
                    await personnel.permit(
                        conn, service, subject, member, "personnel.expiry_authorize"
                    )
                    can_authorize = True
                except ApprovalError as exc:
                    if exc.status != 403:
                        raise
            items.append(
                {k: row[k] for k in row if k not in {"tenant", "expiry_authorization"}}
                | {
                    "expiry_authorized": row["expiry_authorization"] is not None,
                    "actions": {
                        "authorize_expiry": can_authorize and not row["expiry_authorization"],
                        "renew": can_authorize,
                    },
                }
            )
    return {"items": items}


def provider_check(conn, tenant, doc, operation, params):
    """Called under the real supplier tenant/state lock, before the mutation."""
    from apps.mockcorp.domain import BusinessError

    binding = doc.get("personnel")
    if not binding or doc["mode"] != "expiry":
        return
    intake = conn.execute(
        "SELECT facts,status FROM personnel_requests WHERE id=%s AND tenant=%s",
        (binding["id"], tenant),
    ).fetchone()
    if not intake:
        raise BusinessError(409, "expiry_intake_missing")
    facts, status = intake
    grant = conn.execute(
        "SELECT grant_version,status,expires_at,member_binding,expiry_authorization FROM "
        "onboarding_temporary_grants WHERE tenant=%s AND id=%s FOR UPDATE",
        (tenant, facts["grant_id"]),
    ).fetchone()
    monetary = bool(grant and grant[3] and grant[3].get("collection") == "seats")
    if (
        not grant
        or status == "superseded"
        or grant[0] != facts["grant_version"]
        or grant[1] != "active"
        or grant[2] > datetime.now(UTC)
        or not grant[4]
        or operation != ("money.unbind_seat" if monetary else "code.revoke_member")
        or params["resource_id"]
        != ("user_binding:" if monetary else "membership:") + grant[3]["member_id"]
    ):
        raise BusinessError(409, "expiry_grant_superseded_or_inactive")
    hr = conn.execute(
        "SELECT version,employment_end,status,job_role FROM hr_personnel_records "
        "WHERE tenant=%s AND person_id=%s FOR SHARE",
        (tenant, params["person_id"]),
    ).fetchone()
    expected_hr = grant[4].get("hr_record")
    if (
        not hr
        or not expected_hr
        or list(hr)
        != [
            expected_hr["version"],
            datetime.fromisoformat(expected_hr["employment_end"]).date(),
            expected_hr["status"],
            expected_hr["job_role"],
        ]
    ):
        raise BusinessError(409, "expiry_personnel_version_changed_replan_required")
    version = conn.execute(
        "SELECT generation,version,deleted FROM mockcorp_resource_versions WHERE tenant=%s "
        "AND collection=%s AND resource_id=%s",
        (tenant, "seats" if monetary else "members", grant[3]["member_id"]),
    ).fetchone()
    if not version or list(version) != [grant[3][k] for k in ("generation", "version", "deleted")]:
        raise BusinessError(409, "expiry_member_instance_changed")


def provider_complete(conn, tenant, doc):
    if doc.get("personnel") and doc["mode"] == "expiry":
        conn.execute(
            "UPDATE onboarding_temporary_grants SET status='expired' WHERE tenant=%s "
            "AND expiry_request_id=%s AND status='active'",
            (tenant, doc["personnel"]["id"]),
        )
