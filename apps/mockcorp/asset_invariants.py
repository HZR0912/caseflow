"""Supplier invariants also apply to historical HTTP/compensation mutations."""

from apps.mockcorp.domain import BusinessError


def check_owner_changes(conn, tenant, before, after):
    removed = [
        (m["repo_id"], m["user_id"])
        for mid, m in before["members"].items()
        if mid not in after["members"]
    ]
    disabled = {
        uid
        for uid, user in before["users"].items()
        if user["active"] and not after["users"].get(uid, {}).get("active", False)
    }
    if not removed and not disabled:
        return
    rows = conn.execute(
        "SELECT resource_id,data FROM mockcorp_asset_metadata WHERE tenant=%s AND system='code'",
        (tenant,),
    ).fetchall()
    for repo, facts in rows:
        owners = facts.get("owner_account_ids", [])
        if not owners:
            continue
        accounts = conn.execute(
            "SELECT identity_user_id FROM mockcorp_accounts WHERE tenant=%s "
            "AND system='code' AND external_id=ANY(%s)",
            (tenant, owners),
        ).fetchall()
        owner_users = {a[0] for a in accounts}
        if disabled.intersection(owner_users) or any(
            r == repo and uid in owner_users for r, uid in removed
        ):
            raise BusinessError(409, "asset_owner_transfer_required")
