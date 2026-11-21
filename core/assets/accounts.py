"""Current account qualification shared by registration and supplier effects."""

from core.tools.grant import GrantError


async def qualified_account(
    conn,
    tenant,
    system,
    external_id,
    department,
    *,
    receiver=False,
    allow_inactive=False,
    allow_departed=False,
    lock=False,
):
    row = await (
        await conn.execute(
            "SELECT a.identity_user_id,a.data,a.department_id,a.version,l.person_id,"
            "l.version AS link_version,m.active AS person_active,"
            "m.department_id AS person_department,"
            "s.state->'users'->a.identity_user_id AS identity,"
            "(SELECT count(*) FROM asset_account_links x WHERE x.tenant=a.tenant "
            "AND x.system=a.system AND x.external_id=a.external_id "
            "AND x.status!='retired') AS claims "
            "FROM mockcorp_accounts a JOIN asset_account_links l USING(tenant,system,external_id) "
            "JOIN org_members m ON m.tenant=l.tenant AND m.id=l.person_id "
            "JOIN mockcorp_state s ON s.tenant=a.tenant WHERE a.tenant=%s AND a.system=%s "
            "AND a.external_id=%s AND a.department_id=%s AND l.status='confirmed'"
            + (" FOR SHARE OF a,l,m" if lock else ""),
            (tenant, system, external_id, department),
        )
    ).fetchone()
    if (
        not row
        or row["claims"] != 1
        or (not row["person_active"] and not allow_departed)
        or row["person_department"] != department
        or row["data"]["kind"] != "personnel"
        or row["data"]["protected"]
        or not row["identity"]
    ):
        raise GrantError(403, "asset_account_protected_or_unqualified")
    if receiver and row["data"]["receive_eligible"] is not True:
        raise GrantError(403, "asset_receiver_ineligible")
    if receiver and not allow_inactive and not row["identity"]["active"]:
        raise GrantError(409, "asset_receiver_inactive")
    return row


def identity_binding(external_id, row):
    return {
        "external_id": external_id,
        **{k: row[k] for k in ("identity_user_id", "department_id", "person_id", "link_version")},
    }
