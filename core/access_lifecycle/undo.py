"""Read-only Undo preflight. The supplier repeats these checks at conditional commit."""


async def seat_restore_has_capacity(conn, tenant, order, seat_id, *, already_active):
    from core.errors import ApprovalError
    from core.procurement.intake import free_license_seats, license_usage

    try:
        usage = (await license_usage(conn, tenant, [order["id"]]))[order["id"]]
        if usage.get("legacy_frozen") or seat_id in usage.get("refund_seat_ids", ()):
            return False
        # T15 reservations that already have a verified seat are counted only once.
        return free_license_seats(order["quantity"], usage) >= int(not already_active)
    except ApprovalError:
        return False


async def preflight(conn, tenant, effect, *, check_capacity=True):
    state = (
        await (
            await conn.execute("SELECT state FROM mockcorp_state WHERE tenant=%s", (tenant,))
        ).fetchone()
    )["state"]
    for change in effect["changes"]:
        collection, rid = change["collection"], change["id"]
        if collection in {"metadata", "accounts"}:
            table, field = (
                ("mockcorp_asset_metadata", "resource_id")
                if collection == "metadata"
                else ("mockcorp_accounts", "external_id")
            )
            row = await (
                await conn.execute(
                    f"SELECT data,version FROM {table} WHERE tenant=%s "
                    f"AND system=%s AND {field}=%s",
                    (tenant, change["system"], rid),
                )
            ).fetchone()
            actual, version = (row["data"], row["version"]) if row else (None, 0)
        else:
            actual = state[collection].get(rid)
            row = await (
                await conn.execute(
                    "SELECT version FROM mockcorp_resource_versions "
                    "WHERE tenant=%s AND collection=%s AND resource_id=%s",
                    (tenant, collection, rid),
                )
            ).fetchone()
            version = row["version"] if row else 0
        if actual != change["after"] or version != change["after_revision"]:
            return "asset_restore_external_change"
        before = change["before"]
        if check_capacity and collection == "members" and before:
            members = [m for m in state["members"].values() if m["id"] != rid]
            occupied = {m["user_id"] for m in members}
            if (
                before["user_id"] not in occupied and len(occupied) >= state["code_seat_limit"]
            ) or any(
                m["repo_id"] == before["repo_id"] and m["user_id"] == before["user_id"]
                for m in members
            ):
                return "asset_restore_capacity_unavailable"
        if check_capacity and collection == "seats" and before and before["active"]:
            order = state["orders"].get(before["order_id"])
            if not order or not await seat_restore_has_capacity(
                conn, tenant, order, rid, already_active=bool(actual and actual["active"])
            ):
                return "asset_restore_capacity_unavailable"
            if any(
                s["active"]
                and s["id"] != rid
                and s["user_id"] == before["user_id"]
                and s["item"] == before["item"]
                for s in state["seats"].values()
            ):
                return "asset_restore_capacity_unavailable"
    return None
