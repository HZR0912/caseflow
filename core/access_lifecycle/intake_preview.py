"""Typed personnel confirmation shared by form and narrative supplements."""

import json

from cryptography.fernet import InvalidToken

from core.access_lifecycle import personnel
from core.errors import ApprovalError
from core.tools.preview_auth import digest


async def context(conn, service, subject, body):
    member = await personnel.target(conn, subject, body.target_person_id)
    await personnel.permit(conn, service, subject, member, "personnel.request")
    if not member["active"]:
        raise ApprovalError(409, "personnel_target_inactive")
    if body.business_type == "role_change":
        target = await (
            await conn.execute(
                "SELECT id FROM org_departments WHERE tenant=%s AND id=%s AND active",
                (subject.tenant, body.target_department_id),
            )
        ).fetchone()
        if not target:
            raise ApprovalError(403, "personnel_destination_unknown")
    return {
        "purpose": "personnel_intake_v1",
        "tenant": subject.tenant,
        "actor": subject.id,
        "subject": digest(subject.model_dump(mode="json")),
        "person": digest(dict(member)),
        "input": digest(body.model_dump(mode="json")),
    }


async def preview(service, subject, body):
    async with service.connection() as conn:
        bound = await context(conn, service, subject, body)
    token = service.cipher.fernet.encrypt(json.dumps(bound).encode()).decode()
    return {
        "business_type": body.business_type,
        "confirmed_input": body.model_dump(mode="json"),
        "confirmation": token,
        "input_digest": bound["input"],
        "next_responsibility": "HR 确认人员事实与生效时间；盘点后按部门、接收、安全及财务职责审批",
        "effects": "本次提交仅发起流程，未批准的权限或资金动作不会执行",
    }


async def verify(conn, service, subject, body, token):
    try:
        saved = json.loads(service.cipher.fernet.decrypt(token.encode(), ttl=900))
    except (InvalidToken, ValueError, TypeError) as exc:
        raise ApprovalError(409, "personnel_confirmation_expired_or_changed") from exc
    if saved != await context(conn, service, subject, body):
        raise ApprovalError(409, "personnel_confirmation_expired_or_changed")
