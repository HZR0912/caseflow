"""Authorized business labels are derived from real inventory and original effects."""

import pytest

from tests.test_asset_inventory_integration import assets, closed, opa_server  # noqa: F401
from tests.test_p0_p1_http_closure import auth
from tests.test_p6_personnel_integration import advance, confirm, detail, fixture, handover, intake

pytestmark = pytest.mark.integration


async def test_handover_values_follow_current_system_and_receiver_scope(assets):  # noqa: F811
    c = assets
    await fixture(c)
    row = await handover(c, await confirm(c, await intake(c)))
    # Fixture HR also had technical inventory rights to prepare the handover.
    # Remove that extra role to exercise a pure HR reader, through server identity config.
    original_settings = c["holder"][0]
    c["holder"][0] = original_settings.model_copy(
        update={
            "auth_credentials": [
                actor.model_copy(
                    update={
                        "roles": [
                            r for r in actor.roles if r not in {"security_admin", "team_lead"}
                        ]
                    }
                )
                if actor.user_id in {"hr", "finance"}
                else actor
                for actor in c["holder"][0].auth_credentials
            ]
        }
    )
    for actor in ("emp", "lead", "hr", "finance", "security", "peer"):
        result = await detail(c, row, actor)
        transferred = [i for i in result["checklist"] if i["destination"] == "transfer"]
        assert len(transferred) == 2
        if actor in {"hr", "finance"}:
            assert all(
                i["object_status"] == "forbidden" and not i["business_changes"] for i in transferred
            )
        else:
            assert all(i["object_status"] == "known" for i in transferred), transferred
            assert {v["label"] for i in transferred for v in i["business_changes"]} == {
                "仓库负责人",
                "工单接收人",
            }
            assert all(v["basis"] == "preview" for i in transferred for v in i["business_changes"])
        if actor == "peer":
            assert not result["inventory_summary"] and result["followup"] is None
            assert all(
                v["before"] == "无权查看人员" for i in transferred for v in i["business_changes"]
            )
    for actor in ("other",):
        forbidden = await c["client"].get(
            f"/v1/personnel/requests/{row['id']}", headers=auth(actor)
        )
        assert forbidden.status_code == 403, forbidden.text
    c["holder"][0] = original_settings
    execution = (
        await c["client"].get(
            "/v1/approval-requests/" + row["execution"]["id"], headers=auth("lead")
        )
    ).json()
    await advance(c, execution, "foundation")
    actual = await detail(c, row, "lead")
    transfers = [i for i in actual["checklist"] if i["destination"] == "transfer"]
    assert all(i["execution_status"] == "confirmed" for i in transfers)
    assert all(v["basis"] == "receipt" for i in transfers for v in i["business_changes"])


async def test_handover_deleted_and_unknown_are_not_empty_or_completed(assets):  # noqa: F811
    from core.graph.business_changes import handover_projection

    from tests.test_mcp_asset_versions_integration import external_edit

    c = assets
    await fixture(c)
    row = await handover(c, await confirm(c, await intake(c)))
    ticket = next(i for i in row["checklist"] if i["resource_id"].startswith("ticket:"))
    # External disappearance is injected via the supplier transaction and revision log.
    # It is a negative read case, never proof of a successful CaseFlow write.
    external_edit(c, "tickets", ticket["resource_id"].partition(":")[2], None)
    actual = await detail(c, row, "lead")
    deleted = next(i for i in actual["checklist"] if i["resource_id"] == ticket["resource_id"])
    assert deleted["object_status"] == "deleted"
    assert deleted["object_name"] == "对象已删除" and deleted["business_changes"] == []
    async with c["service"].connection() as conn:
        saved = await (
            await conn.execute("SELECT * FROM personnel_requests WHERE id=%s", (row["id"],))
        ).fetchone()
        # Synthetic missing reference only exercises projection; it is never persisted.
        unknown = await handover_projection(
            conn,
            c["service"],
            c["subjects"]["lead"],
            saved,
            [{**ticket, "resource_id": "ticket:never-observed"}],
            [],
            [],
            receiver_only=False,
        )
    assert unknown[0]["object_status"] == "unknown"
    assert unknown[0]["object_name"] == "对象未知，待核对"
    assert unknown[0]["business_changes"] == []
