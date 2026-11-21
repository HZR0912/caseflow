"""Coordination only: original sessions, submissions, approvals and receipts are truth."""

from uuid import NAMESPACE_URL, UUID, uuid5

from psycopg.types.json import Jsonb
from pydantic import Field

from core.assistant.service import Conversations
from core.errors import ApprovalError
from core.graph.approval_service import digest
from core.graph.contracts import StrictModel
from core.graph.onboarding_p5 import visible_people


class BatchCreate(StrictModel):
    expected_version: int = Field(ge=0)
    person_ids: list[str] = Field(min_length=2, max_length=10)
    item_ids: list[str] = Field(default_factory=list, max_length=5)


async def create(conversations, subject, sid, key, body, catalog):
    view = await conversations.get(subject, sid)
    if view["business_type"] != "onboarding":
        raise ApprovalError(409, "assistant_business_mismatch")
    people = {
        p["person_id"]: p for p in (await visible_people(conversations.approvals, subject))["items"]
    }
    if len(set(body.person_ids)) != len(body.person_ids) or len(set(body.item_ids)) != len(
        body.item_ids
    ):
        raise ApprovalError(422, "assistant_batch_duplicate_selection")
    if any(p not in people for p in body.person_ids):
        raise ApprovalError(403, "assistant_batch_person_out_of_scope")
    if len({people[p]["department_id"] for p in body.person_ids}) != 1:
        raise ApprovalError(409, "assistant_batch_single_department_required")
    if not set(body.item_ids).issubset(catalog):
        raise ApprovalError(422, "assistant_batch_catalog_selection_invalid")
    fingerprint = digest(body.model_dump(mode="json"))
    bid = str(uuid5(NAMESPACE_URL, "assistant-onboarding-batch:" + sid + ":" + key))
    async with (
        conversations.approvals.session("assistant:" + sid, wait_for_lock=True) as (conn, _),
        conn.transaction(),
    ):
        row = await conversations.row(conn, subject, sid, lock=True)
        prior = await (
            await conn.execute(
                "SELECT * FROM assistant_onboarding_batches WHERE session_id=%s", (sid,)
            )
        ).fetchone()
        if prior:
            if str(prior["creation_key"]) != key or prior["input_hash"] != fingerprint:
                raise ApprovalError(409, "assistant_batch_already_created")
        else:
            conversations.version(row, body.expected_version)
            used = await (
                await conn.execute(
                    "SELECT EXISTS(SELECT 1 FROM assistant_proposals WHERE session_id=%s) "
                    "OR EXISTS(SELECT 1 FROM assistant_submissions WHERE session_id=%s) AS used",
                    (sid, sid),
                )
            ).fetchone()
            if used["used"]:
                raise ApprovalError(409, "assistant_batch_requires_unsubmitted_session")
            bound = Conversations(conversations.approvals.on_connection(conn))
            demand = None
            if body.item_ids:
                demand = await bound.create(subject, "procurement", str(uuid5(UUID(bid), "demand")))
            await conn.execute(
                "INSERT INTO assistant_onboarding_batches(id,session_id,tenant,owner_id,"
                "creation_key,input_hash,demand_session_id,item_ids) "
                "VALUES(%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    bid,
                    sid,
                    subject.tenant,
                    subject.id,
                    key,
                    fingerprint,
                    demand["id"] if demand else None,
                    Jsonb(sorted(body.item_ids)),
                ),
            )
            for person in sorted(body.person_ids):
                child = await bound.create(subject, "onboarding", str(uuid5(UUID(bid), person)))
                await conn.execute(
                    "INSERT INTO assistant_onboarding_batch_members(batch_id,person_id,session_id) "
                    "VALUES(%s,%s,%s)",
                    (bid, person, child["id"]),
                )
            await conn.execute(
                "UPDATE memory_sessions SET version=version+1,current_revision=NULL WHERE id=%s",
                (sid,),
            )
            await conversations.event(
                conn,
                sid,
                "onboarding_batch_created",
                {"batch_id": bid, "member_count": len(body.person_ids)},
            )
            await conversations.approvals.audit.append(
                conn,
                subject.tenant,
                "user:" + subject.id,
                "assistant.onboarding.batch.create",
                {"batch_id": bid, "member_count": len(body.person_ids)},
            )
    return await get(conversations, subject, sid)


async def membership(conn, sid):
    return await (
        await conn.execute(
            "SELECT b.*,m.person_id FROM assistant_onboarding_batches b "
            "LEFT JOIN assistant_onboarding_batch_members m "
            "ON m.batch_id=b.id AND m.session_id=%s "
            "WHERE b.session_id=%s OR b.demand_session_id=%s OR m.session_id=%s",
            (sid, sid, sid, sid),
        )
    ).fetchone()


async def guard(conn, sid, payload):
    batch = await membership(conn, sid)
    if not batch:
        return
    active = await (
        await conn.execute(
            "SELECT 1 FROM memory_sessions WHERE id=%s AND deleted_at IS NULL AND expires_at>now()",
            (batch["session_id"],),
        )
    ).fetchone()
    if not active:
        raise ApprovalError(410, "assistant_batch_conversation_gone")
    if str(batch["session_id"]) == sid:
        raise ApprovalError(409, "assistant_batch_use_member_sessions")
    members = await (
        await conn.execute(
            "SELECT person_id FROM assistant_onboarding_batch_members "
            "WHERE batch_id=%s ORDER BY person_id",
            (batch["id"],),
        )
    ).fetchall()
    people = [m["person_id"] for m in members]
    if str(batch["demand_session_id"]) == sid:
        lines = payload.get("lines", [])
        if (
            sorted(payload.get("onboarding_person_ids", [])) != people
            or sorted(line["item_id"] for line in lines) != batch["item_ids"]
            or any(
                line["quantity"] != len(people)
                or line.get("assignee_ids")
                or line.get("reuse_order_id")
                or line.get("reuse_allocations")
                for line in lines
            )
            or payload.get("assignee_ids")
            or payload.get("revision_of")
        ):
            raise ApprovalError(409, "assistant_batch_aggregate_demand_required")
    else:
        if payload.get("target_person_ids") != [batch["person_id"]]:
            raise ApprovalError(409, "assistant_batch_member_target_mismatch")
        if batch["item_ids"]:
            original = await (
                await conn.execute(
                    "SELECT request_id FROM assistant_submissions "
                    "WHERE session_id=%s ORDER BY created_at LIMIT 1",
                    (batch["demand_session_id"],),
                )
            ).fetchone()
            if not original or payload.get("procurement") != {
                "demand_request_id": original["request_id"]
            }:
                raise ApprovalError(409, "assistant_batch_aggregate_demand_required")
        elif payload.get("procurement"):
            raise ApprovalError(409, "assistant_batch_purchase_requires_new_batch")


async def get(conversations, subject, sid):
    await conversations.get(subject, sid)
    async with conversations.approvals.connection() as conn:
        batch = await membership(conn, sid)
        if not batch:
            return None
        await conversations.row(conn, subject, str(batch["session_id"]))
        rows = await (
            await conn.execute(
                "SELECT person_id,session_id FROM assistant_onboarding_batch_members "
                "WHERE batch_id=%s ORDER BY person_id",
                (batch["id"],),
            )
        ).fetchall()

    async def projection(session_id):
        view = await conversations.get(subject, str(session_id))
        requests = []
        for submission in view["submissions"]:
            value = await conversations.approvals.get(submission["request_ref"]["id"], subject)
            requests.append(
                {
                    "id": value["id"],
                    "status": value["status"],
                    "current_gate": value.get("current_gate"),
                }
            )
        return {"session_id": str(session_id), "requests": requests}

    members = [{"person_id": r["person_id"], **await projection(r["session_id"])} for r in rows]
    demand = await projection(batch["demand_session_id"]) if batch["demand_session_id"] else None
    return {
        "id": str(batch["id"]),
        "root_session_id": str(batch["session_id"]),
        "item_ids": batch["item_ids"],
        "members": members,
        "demand": demand,
    }
