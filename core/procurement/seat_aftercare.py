"""Source-bound procurement seat aftercare; intake does not grant asset authority."""

import json
from copy import copy
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID, uuid4

from core.assets.contracts import InventoryRequest
from core.assets.scope import authorize
from core.assistant.draft_history import is_batch, submission_refs
from core.errors import ApprovalError
from core.graph.contracts import StrictModel
from core.memory.organization import ensure_active_member, managed_departments_for
from core.procurement.allocation_verification import current_subject, require_readable
from core.procurement.intake import license_usage
from core.procurement.manual_closure import require_open
from core.tools.grant import GrantError
from core.tools.preview_auth import digest
from cryptography.fernet import InvalidToken
from pydantic import Field, StrictBool, model_validator

Intent = Literal["seat_rebind", "seat_refund"]
STALE = "confirmed_plan_changed_or_expired"
UNKNOWN = "procurement_existing_effects_require_original_reconciliation"
UNPROVEN = "seat_aftercare_evidence_unproven"
DENIED = "seat_aftercare_forbidden"
KEY_CONFLICT = "seat_rebind_key_conflict"
TTL = timedelta(minutes=5)


class Selection(StrictModel):
    request_id: str = Field(min_length=1, max_length=100)
    order_id: str = Field(min_length=1, max_length=100)
    seat_id: str = Field(min_length=1, max_length=100)
    receiver_person_id: str = Field(min_length=1, max_length=100)
    reason: str = Field(min_length=1, max_length=500, pattern=r"\S")


class RebindSubmit(Selection):
    confirmation: str = Field(min_length=1, max_length=8192)


class AssetReview(StrictModel):
    preview: StrictBool | None = None
    confirmation: str | None = Field(default=None, min_length=1, max_length=8192)

    @model_validator(mode="after")
    def one_action(self):
        if self.model_fields_set not in ({"preview"}, {"confirmation"}) or not (
            self.preview is True or self.confirmation
        ):
            raise ValueError("seat_rebind_review_action_required")
        return self


def _approval_error(exc):
    return ApprovalError(exc.status, exc.detail)


async def _subject(conn, service, subject):
    current_subject(service, subject)
    member = await ensure_active_member(conn, subject)
    if not member or member["department_id"] != subject.department_id:
        raise ApprovalError(403, DENIED)


async def _source(conn, service, subject, rid):
    source = await service.row(conn, rid, subject)
    await require_readable(conn, service, source, subject)
    return source


def _eligible_source(source):
    return (
        source.get("workflow_version") == 2
        and bool(source["snapshot"].get("procurement"))
        and not source["snapshot"].get("onboarding_p5")
    )


async def _conversation(conn, conv, subject, sid, *, lock=False):
    await _subject(conn, conv.approvals, subject)
    row = await conv.row(conn, subject, sid, lock=lock)
    if row["business_type"] != "procurement" or await is_batch(conn, sid):
        raise ApprovalError(409, "assistant_business_mismatch")
    return {
        sub["request_ref"]["id"]
        for sub in await submission_refs(conn, sid)
        if sub["request_ref"]["kind"] == "approval"
    }


async def _conversation_source(conn, conv, subject, sid, rid, *, lock=False):
    refs = await _conversation(conn, conv, subject, sid, lock=lock)
    if rid not in refs:
        raise ApprovalError(403, DENIED)
    source = await _source(conn, conv.approvals, subject, rid)
    if source["requester"] != subject.id:
        raise ApprovalError(403, DENIED)
    return source


async def _authority(conn, service, subject, holder, receiver=None):
    if not holder or not subject.has_role("finance", "admin"):
        return False
    try:
        for person in {holder, receiver} - {None}:
            for action, system in (("inventory.read", "money"), ("inventory.finance", None)):
                _, allow = await authorize(
                    conn, service.policy, subject, person, action=action, system=system
                )
                if not allow:
                    return False
        return True
    except GrantError as exc:
        if exc.status == 403:
            return False
        raise _approval_error(exc) from exc


async def _people(conn, subject, department):
    managed = await managed_departments_for(conn, subject)
    colleagues = department in managed and subject.has_role("team_lead", "hr", "finance", "admin")
    rows = await (
        await conn.execute(
            "SELECT m.id AS person_id,h.display_name,a.external_id,a.identity_user_id, "
            "a.version,l.version AS link_version,a.data->'receive_eligible'='true' AS eligible, "
            "COALESCE(v.version,0) AS identity_version "
            "FROM org_members m JOIN org_departments d ON d.tenant=m.tenant "
            "AND d.id=m.department_id AND d.active "
            "JOIN asset_account_links l ON l.tenant=m.tenant AND l.person_id=m.id "
            "AND l.system='money' AND l.status='confirmed' "
            "JOIN mockcorp_accounts a ON a.tenant=l.tenant AND a.system=l.system "
            "AND a.external_id=l.external_id AND a.department_id=m.department_id "
            "JOIN mockcorp_state s ON s.tenant=m.tenant "
            "LEFT JOIN mockcorp_resource_versions v ON v.tenant=a.tenant AND v.collection='users' "
            "AND v.resource_id=a.identity_user_id "
            "LEFT JOIN hr_personnel_records h ON h.tenant=m.tenant AND h.person_id=m.id "
            "AND h.status='confirmed' "
            "WHERE m.tenant=%s AND m.department_id=%s AND m.active AND (m.id=%s OR %s) "
            "AND a.data->>'kind'='personnel' AND a.data->'protected'='false' "
            "AND s.state->'users'->a.identity_user_id->'active'='true' "
            "AND NOT EXISTS (SELECT 1 FROM asset_account_links x WHERE x.tenant=l.tenant "
            "AND x.system=l.system AND x.status!='retired' AND "
            "((x.person_id=l.person_id AND x.external_id<>l.external_id) OR "
            "(x.external_id=l.external_id AND x.person_id<>l.person_id))) "
            "ORDER BY m.id LIMIT 201",
            (subject.tenant, department, subject.id, colleagues),
        )
    ).fetchall()
    if len(rows) > 200:
        raise ApprovalError(409, UNPROVEN)
    return {row["person_id"]: row for row in rows}


async def _evidence(conn, service, subject, source):
    from core.procurement.delivery import current_seat, source_seat_evidence

    if not _eligible_source(source):
        raise ApprovalError(409, "seat_aftercare_standalone_purchase_required")
    await require_open(conn, subject.tenant, source["id"])
    try:
        proof = await source_seat_evidence(conn, service, source, subject=subject)
    except (ValueError, KeyError, TypeError) as exc:
        raise ApprovalError(409, UNPROVEN) from exc
    if proof["reason"]:
        raise ApprovalError(409, proof["reason"])
    if not proof["orders"]:
        raise ApprovalError(409, "seat_aftercare_original_payment_required")
    orders = {order["order_id"]: order for order in proof["orders"]}
    usage = await license_usage(conn, subject.tenant, sorted(orders))
    if any(order["reserved"] for order in usage.values()):
        raise ApprovalError(409, UNKNOWN)
    department = source["snapshot"]["procurement"].get("department_id")
    if not department:
        raise ApprovalError(409, UNPROVEN)
    people = await _people(conn, subject, department)
    seats = {}
    for delivery in proof["deliveries"]:
        oid = delivery["order_id"]
        if oid not in orders or orders[oid]["item_id"] != delivery["item_id"]:
            continue
        current = await current_seat(conn, source, delivery)
        if current["status"] == "verified" and current["person_id"] and current["resource_version"]:
            seats[delivery["seat_id"]] = (delivery, current)
    return department, orders, seats, people


async def discover(conv, subject, sid, intent, request_id):
    service = conv.approvals
    async with service.session() as (conn, _):
        refs = await _conversation(conn, conv, subject, sid)
        sources = {}
        for rid in sorted(refs):
            try:
                row = await _source(conn, service, subject, rid)
            except ApprovalError as exc:
                if exc.status not in {403, 404}:
                    raise
                continue
            if row["requester"] == subject.id and _eligible_source(row):
                sources[rid] = row
        result = dict(
            intent=intent,
            status="choose_request",
            sources=[{"request_id": rid} for rid in sources],
            orders=[],
            receivers=[],
            route=None,
        )
        if not request_id and len(sources) == 1:
            request_id = next(iter(sources))
        if request_id is None:
            if not sources:
                result.update(status="blocked", reason="seat_aftercare_no_readable_source")
            return result
        source = sources.get(request_id)
        if not source:
            if request_id not in refs:
                raise ApprovalError(403, DENIED)
            source = await _conversation_source(conn, conv, subject, sid, request_id)
        result["request_id"] = request_id
        if intent == "seat_refund":
            from core.procurement.seat_refund_workflow import discover as discover_refunds

            return await discover_refunds(conn, service, subject, source, result)
        try:
            _, orders, seats, people = await _evidence(conn, service, subject, source)
        except ApprovalError as exc:
            if exc.status != 409:
                raise
            result.update(status="blocked", reason=exc.detail)
            if exc.detail == UNKNOWN:
                result["allocation_check_url"] = (
                    f"/v1/procurement/requests/{request_id}/allocation-check"
                )
            return result
        groups = {
            oid: {"order_id": oid, "item_id": order["item_id"], "seats": []}
            for oid, order in orders.items()
        }
        holders = set()
        for seat_id, (delivery, current) in seats.items():
            holder = current["person_id"]
            holders.add(holder)
            groups[delivery["order_id"]]["seats"].append(
                dict(
                    seat_id=seat_id,
                    holder_person_id=holder if holder in people else None,
                    resource_version=current["resource_version"],
                )
            )
        result["orders"] = list(groups.values())
        result["receivers"] = [
            {k: row[k] for k in ("person_id", "display_name")}
            for row in people.values()
            if row["eligible"] and (holders - {row["person_id"]})
        ]
        if not seats or not result["receivers"]:
            return {**result, "status": "blocked", "reason": "seat_aftercare_no_eligible_selection"}
        direct = all(
            [await _authority(conn, service, subject, holder) for holder in sorted(holders)]
        )
        return {**result, "status": "ready", "route": "direct" if direct else "asset_review"}


def _input(body):
    return {**body.model_dump(exclude={"confirmation"}), "reason": body.reason.strip()}


async def _selection(conn, service, subject, source, fields, *, requester, handler=False):
    department, orders, seats, people = await _evidence(conn, service, subject, source)
    order = orders.get(fields["order_id"])
    pair = seats.get(fields["seat_id"])
    if not order or not pair or pair[0]["order_id"] != fields["order_id"]:
        raise ApprovalError(409, UNPROVEN)
    delivery, current = pair
    holder = current["person_id"]
    receiver = people.get(fields["receiver_person_id"])
    if not receiver:
        raise ApprovalError(403, DENIED)
    if not receiver["eligible"] or holder == receiver["person_id"]:
        raise ApprovalError(409, "seat_rebind_receiver_ineligible")
    direct = await _authority(conn, service, subject, holder, receiver["person_id"])
    if handler and not direct:
        raise ApprovalError(403, DENIED)
    selection = dict(
        **fields,
        requester=requester,
        department_id=department,
        item_id=order["item_id"],
        holder_person_id=holder,
        resource_version=current["resource_version"],
        source_plan_hash=source["plan_hash"],
        payment_receipt_key=order["receipt_key"],
        delivery_receipt_key=delivery["receipt_key"],
        delivery_request_id=delivery["source_id"],
        receiver_mapping_digest=digest(receiver),
    )
    return selection, "direct" if direct else "asset_review", holder in people


def _public(selection, *, holder_visible):
    fields = (
        "request_id",
        "order_id",
        "seat_id",
        "item_id",
        "holder_person_id",
        "receiver_person_id",
        "reason",
    )
    result = {field: selection[field] for field in fields}
    if not holder_visible:
        result["holder_person_id"] = None
    return result


async def _inventory(inventory, subject, selection, bearer):
    try:
        snapshot = await inventory.create(
            subject, InventoryRequest(person_id=selection["holder_person_id"]), bearer
        )
    except GrantError as exc:
        raise _approval_error(exc) from exc
    money = snapshot.systems["money"]
    if money.status in {"timeout", "unavailable", "invalid_response"}:
        raise ApprovalError(503, "seat_rebind_inventory_unavailable")
    if money.status == "forbidden":
        raise ApprovalError(403, DENIED)
    if not money.complete:
        raise ApprovalError(409, UNPROVEN)
    return snapshot.id


async def _prepare(service, inventory, subject, case_id, snapshot_id, selection):
    from core.assets.workflow import prepare_seat_rebind

    try:
        return await prepare_seat_rebind(
            service,
            inventory,
            subject,
            case_id=case_id,
            snapshot_id=snapshot_id,
            selection=selection,
        )
    except GrantError as exc:
        raise _approval_error(exc) from exc


def _bound_inventory(inventory, service):
    bound = copy(inventory)
    bound.approvals = service
    return bound


def _claims(subject, scope, case_id, selection, route, snapshot_id, prepared):
    return dict(
        purpose="procurement_seat_rebind_v1",
        tenant=subject.tenant,
        actor=subject.id,
        subject_digest=digest(subject.model_dump(mode="json")),
        scope=scope,
        case_id=case_id,
        route=route,
        selection_digest=digest(selection),
        snapshot_id=snapshot_id,
        approval_digest=digest(prepared.snapshot) if prepared else None,
    )


async def _preview(service, inventory, subject, scope, case_id, selection, route, visible, bearer):
    snapshot_id, prepared = None, None
    if route == "direct":
        snapshot_id = await _inventory(inventory, subject, selection, bearer)
        prepared = await _prepare(service, inventory, subject, case_id, snapshot_id, selection)
    claims = _claims(subject, scope, case_id, selection, route, snapshot_id, prepared)
    expires = (datetime.now(UTC) + TTL).isoformat()
    token = service.cipher.fernet.encrypt(json.dumps({**claims, "expires_at": expires}).encode())
    return dict(
        route=route,
        confirmation=token.decode(),
        confirmed_digest=digest(claims),
        expires_at=expires,
        selection=_public(selection, holder_visible=visible),
    )


def _open_confirmation(service, subject, scope, token):
    try:
        claims = json.loads(service.cipher.fernet.decrypt(token.encode()))
        expires = datetime.fromisoformat(claims.pop("expires_at"))
        UUID(claims["case_id"])
        if (
            claims["purpose"] != "procurement_seat_rebind_v1"
            or claims["tenant"] != subject.tenant
            or claims["actor"] != subject.id
            or claims["scope"] != scope
            or expires <= datetime.now(UTC)
            or claims["subject_digest"] != digest(subject.model_dump(mode="json"))
        ):
            raise ValueError("seat_rebind_confirmation_binding")
        return claims
    except (InvalidToken, ValueError, KeyError, TypeError) as exc:
        raise ApprovalError(409, STALE) from exc


async def preview_conversation(conv, inventory, subject, sid, body, bearer):
    service = conv.approvals
    async with service.session() as (conn, _):
        source = await _conversation_source(conn, conv, subject, sid, body.request_id)
        selection, route, visible = await _selection(
            conn, service, subject, source, _input(body), requester=subject.id
        )
    return await _preview(
        service, inventory, subject, sid, str(uuid4()), selection, route, visible, bearer
    )


def _seal_selection(service, subject, case_id, selection):
    data = dict(tenant=subject.tenant, case_id=case_id, requester=subject.id, selection=selection)
    return service.cipher.fernet.encrypt(json.dumps(data).encode())


def open_selection(service, row):
    try:
        data = json.loads(service.cipher.fernet.decrypt(bytes(row["sealed_selection"])))
        selection = data["selection"]
        if (data["tenant"], data["case_id"], data["requester"]) != (
            row["tenant"],
            str(row["id"]),
            row["requester"],
        ) or (
            selection["request_id"],
            selection["order_id"],
            selection["seat_id"],
            selection["requester"],
        ) != (row["source_request_id"], row["order_id"], row["seat_id"], row["requester"]):
            raise ValueError("seat_rebind_case_binding")
        return selection
    except (InvalidToken, ValueError, KeyError, TypeError) as exc:
        raise ApprovalError(409, UNPROVEN) from exc


async def _case(conn, subject, *, case_id=None, key=None, lock=False):
    where = "id=%s" if case_id is not None else "requester=%s AND business_key=%s"
    params = (case_id,) if case_id is not None else (subject.id, key)
    return await (
        await conn.execute(
            "SELECT * FROM procurement_seat_rebind_cases WHERE tenant=%s AND "
            + where
            + (" FOR UPDATE" if lock else ""),
            (subject.tenant, *params),
        )
    ).fetchone()


def _result(row, *, asset_visible=True):
    case_id = str(row["id"])
    asset_id = row["asset_request_id"] if asset_visible else None
    return dict(
        case_id=case_id,
        status=row["status"],
        request_ref=(
            {"kind": "approval", "id": asset_id}
            if asset_id
            else {"kind": "seat_rebind_case", "id": case_id}
        ),
    )


async def _asset_visible(conn, service, subject, row):
    if not row["asset_request_id"]:
        return False
    try:
        await _source(conn, service, subject, row["asset_request_id"])
    except ApprovalError as exc:
        if exc.status not in {403, 404}:
            raise
        return False
    return True


async def _lock_input(conn, tenant, actor, key):
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
        (f"seat-rebind:{tenant}:{actor}:{key}",),
    )


async def _lock_evidence(conn, subject, rid):
    # Supplier allocation is inventory -> source. Do not hold source across a supplier call.
    await conn.execute(
        "SELECT tenant FROM mockcorp_state WHERE tenant=%s FOR SHARE", (subject.tenant,)
    )
    await conn.execute(
        "SELECT id FROM approval_requests WHERE tenant=%s AND id=%s FOR UPDATE",
        (subject.tenant, rid),
    )


async def _confirmed(service, inventory, subject, scope, claims, selection, route):
    case_id, snapshot_id = claims["case_id"], claims["snapshot_id"]
    if claims["selection_digest"] != digest(selection) or claims["route"] != route:
        raise ApprovalError(409, STALE)
    try:
        prepared = (
            await _prepare(service, inventory, subject, case_id, snapshot_id, selection)
            if route == "direct"
            else None
        )
    except ApprovalError as exc:
        if exc.status in {404, 409} or (
            exc.status == 403 and exc.detail == "inventory_scope_changed"
        ):
            raise ApprovalError(409, STALE) from exc
        raise
    if claims != _claims(subject, scope, case_id, selection, route, snapshot_id, prepared):
        raise ApprovalError(409, STALE)
    return prepared


async def _finish(conn, service, subject, case_id, prepared, *, key=None, input_hash=None):
    from core.assets.workflow import submit_seat_rebind

    created = await submit_seat_rebind(service, subject, case_id=case_id, prepared=prepared)
    row = await (
        await conn.execute(
            "UPDATE procurement_seat_rebind_cases SET status='submitted',asset_request_id=%s, "
            "handler=%s,handler_key=%s,handler_input_hash=%s WHERE tenant=%s AND id=%s "
            "AND status='pending_asset_review' RETURNING *",
            (created["id"], subject.id if key else None, key, input_hash, subject.tenant, case_id),
        )
    ).fetchone()
    if not row:
        raise ApprovalError(409, STALE)
    return row


async def _rebuild(conn, service, subject, source, fields, *, requester, handler=False):
    try:
        return await _selection(
            conn, service, subject, source, fields, requester=requester, handler=handler
        )
    except ApprovalError as exc:
        if exc.status == 409 and exc.detail != UNKNOWN:
            raise ApprovalError(409, STALE) from exc
        raise


async def submit_conversation(conv, inventory, subject, sid, key, body):
    service = conv.approvals
    fields = _input(body)
    input_hash = digest({"sid": sid, "selection": fields})
    async with service.session() as (conn, _), conn.transaction():
        await _lock_input(conn, subject.tenant, subject.id, key)
        # Authorize the locator before acquiring any source business lock.
        await _conversation_source(conn, conv, subject, sid, body.request_id, lock=True)
        if existing := await _case(conn, subject, key=key):
            if existing["input_hash"] != input_hash:
                raise ApprovalError(409, KEY_CONFLICT)
            return _result(
                existing, asset_visible=await _asset_visible(conn, service, subject, existing)
            )
        claims = _open_confirmation(service, subject, sid, body.confirmation)
        await _lock_evidence(conn, subject, body.request_id)
        source = await _source(conn, service, subject, body.request_id)
        selection, route, _ = await _rebuild(
            conn, service, subject, source, fields, requester=subject.id
        )
        case_id = claims["case_id"]
        bound = service.on_connection(conn)
        prepared = await _confirmed(
            bound, _bound_inventory(inventory, bound), subject, sid, claims, selection, route
        )
        row = await (
            await conn.execute(
                "INSERT INTO procurement_seat_rebind_cases "
                "(id,tenant,source_request_id,order_id,seat_id,"
                "requester,business_key,input_hash,sealed_selection,status) "
                "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,'pending_asset_review') "
                "ON CONFLICT (id) DO NOTHING RETURNING *",
                (
                    case_id,
                    subject.tenant,
                    body.request_id,
                    body.order_id,
                    body.seat_id,
                    subject.id,
                    key,
                    input_hash,
                    _seal_selection(service, subject, case_id, selection),
                ),
            )
        ).fetchone()
        if not row:
            raise ApprovalError(409, STALE)
        if prepared:
            row = await _finish(conn, bound, subject, case_id, prepared)
        else:
            await service.audit.append(
                conn,
                subject.tenant,
                subject.id,
                "procurement.seat_rebind_intake",
                {"case_id": case_id, "source_request_id": body.request_id},
            )
        return _result(row)


async def _read_case(conn, service, subject, case_id, *, handler=False, lock=False):
    row = await _case(conn, subject, case_id=case_id, lock=lock)
    if not row:
        raise ApprovalError(404, "seat_rebind_case_not_found")
    source = await _source(conn, service, subject, row["source_request_id"])
    selection = open_selection(service, row)
    direct = await _authority(
        conn, service, subject, selection["holder_person_id"], selection["receiver_person_id"]
    )
    if not direct and (handler or row["requester"] != subject.id):
        raise ApprovalError(403, DENIED)
    return row, source, selection, direct


async def _case_view(conn, service, subject, row, selection, direct):
    people = await _people(conn, subject, selection["department_id"])
    public = _public(selection, holder_visible=selection["holder_person_id"] in people)
    if selection["receiver_person_id"] not in people:
        public["receiver_person_id"] = None
    return {
        **_result(row, asset_visible=await _asset_visible(conn, service, subject, row)),
        "selection": public,
        "can_preview": direct and row["status"] == "pending_asset_review",
    }


async def get_case(service, subject, case_id):
    async with service.session() as (conn, _):
        await _subject(conn, service, subject)
        row, _, selection, direct = await _read_case(conn, service, subject, case_id)
        return await _case_view(conn, service, subject, row, selection, direct)


async def list_cases(service, subject, rid):
    async with service.session() as (conn, _):
        await _subject(conn, service, subject)
        await _source(conn, service, subject, rid)
        rows = await (
            await conn.execute(
                "SELECT * FROM procurement_seat_rebind_cases "
                "WHERE tenant=%s AND source_request_id=%s "
                "ORDER BY created_at DESC,id DESC LIMIT 50",
                (subject.tenant, rid),
            )
        ).fetchall()
        items = []
        for row in rows:
            selection = open_selection(service, row)
            direct = await _authority(
                conn,
                service,
                subject,
                selection["holder_person_id"],
                selection["receiver_person_id"],
            )
            if direct or row["requester"] == subject.id:
                items.append(await _case_view(conn, service, subject, row, selection, direct))
        return {"items": items}


def _case_fields(selection):
    return {field: selection[field] for field in Selection.model_fields}


def _same_case_selection(saved, current):
    # Handler may take a new inventory snapshot, but must not silently move to
    # another holder, remapped receiver, order or delivery from the intake.
    if saved != current:
        raise ApprovalError(409, STALE)


async def preview_case(service, inventory, subject, case_id, bearer):
    async with service.session() as (conn, _):
        await _subject(conn, service, subject)
        row, source, saved, _ = await _read_case(conn, service, subject, case_id, handler=True)
        if row["status"] != "pending_asset_review":
            raise ApprovalError(409, "seat_rebind_case_not_pending")
        selection, route, visible = await _rebuild(
            conn,
            service,
            subject,
            source,
            _case_fields(saved),
            requester=row["requester"],
            handler=True,
        )
        _same_case_selection(saved, selection)
    return await _preview(
        service, inventory, subject, "case:" + case_id, case_id, selection, route, visible, bearer
    )


async def submit_case(service, inventory, subject, case_id, key, token):
    scope = "case:" + case_id
    input_hash = digest({"case_id": case_id, "confirmation": token})
    async with service.session() as (conn, _), conn.transaction():
        await _lock_input(conn, subject.tenant, subject.id, key)
        await _subject(conn, service, subject)
        row, _, _, _ = await _read_case(conn, service, subject, case_id, handler=True)
        existing = await (
            await conn.execute(
                "SELECT * FROM procurement_seat_rebind_cases WHERE tenant=%s AND handler=%s "
                "AND handler_key=%s",
                (subject.tenant, subject.id, key),
            )
        ).fetchone()
        if existing:
            if existing["input_hash"] and existing["handler_input_hash"] != input_hash:
                raise ApprovalError(409, KEY_CONFLICT)
            return _result(
                existing, asset_visible=await _asset_visible(conn, service, subject, existing)
            )
        await _lock_evidence(conn, subject, row["source_request_id"])
        row, source, saved, _ = await _read_case(
            conn, service, subject, case_id, handler=True, lock=True
        )
        if row["status"] != "pending_asset_review":
            raise ApprovalError(409, "seat_rebind_case_not_pending")
        claims = _open_confirmation(service, subject, scope, token)
        if claims["case_id"] != case_id:
            raise ApprovalError(409, STALE)
        selection, route, _ = await _rebuild(
            conn,
            service,
            subject,
            source,
            _case_fields(saved),
            requester=row["requester"],
            handler=True,
        )
        _same_case_selection(saved, selection)
        bound = service.on_connection(conn)
        prepared = await _confirmed(
            bound, _bound_inventory(inventory, bound), subject, scope, claims, selection, route
        )
        updated = await _finish(
            conn, bound, subject, case_id, prepared, key=key, input_hash=input_hash
        )
        return _result(updated)
