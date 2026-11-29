"""D6 deterministic evidence/confirmation safety over actual PG/OPA and ASGI MockCorp."""

from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

import pytest
from core.assistant.model import ConfiguredModel

from tests.test_access_lifecycle_integration import fixture
from tests.test_asset_inventory_integration import assets, closed, opa_server
from tests.test_d2_assistant_integration import BASE, new, ok, post
from tests.test_d3_assistant_integration import ScriptedModel, install
from tests.test_p0_p1_http_closure import auth
from tests.test_p5_onboarding_integration import prepare_person, prepare_template
from tests.test_p6_dual_scope_integration import setup_transfer

__all__ = ["assets", "closed", "opa_server"]
pytestmark = pytest.mark.integration


async def setup(c, operation="offboarding"):
    if operation == "offboarding":
        await fixture(c)
        await prepare_template(c)
        await prepare_person(c, "emp", username="inventory1")
    else:
        c["d6_source"] = await setup_transfer(c, start=False, unrelated=True)
        from apps.api.assets import get_inventory_service
        from core.assets.service import InventoryService

        c["inventory"] = InventoryService(
            c["service"],
            c["holder"][0].provider_grant_secret.get_secret_value(),
            "http://provider",
            client=c["provider"],
        )
        c["api"].dependency_overrides[get_inventory_service] = lambda: c["inventory"]
    c["holder"][0] = c["holder"][0].model_copy(
        update={
            "auth_credentials": [
                v.model_copy(
                    update={
                        "roles": [*v.roles, "finance", "security_admin"],
                        "managed_departments": ["front", "back"],
                        "capabilities": [
                            *v.capabilities,
                            "finance.preview_balance",
                            "assets.manage",
                        ],
                    }
                )
                if v.user_id == "hr"
                else v.model_copy(
                    update={
                        "roles": [*v.roles, "security_admin"],
                        "capabilities": [*v.capabilities, "assets.manage"],
                    }
                )
                if v.user_id == "limited"
                else v
                for v in c["holder"][0].auth_credentials
            ]
        }
    )


def goal(operation):
    if operation == "offboarding":
        return "请为 Trusted emp 现在办理离职，查询盘点并提出交接建议，未经确认不要执行。"
    if operation == "role_change":
        return (
            "请为 Trusted emp 现在转岗到 destination_engineer，说明保留、撤销及新增范围。"
            "对源项目下需要交接的未结工单，依据实际盘点合格候选逐项提出接收建议。"
        )
    return "请为 Trusted emp 现在申请临时授权 destination_engineer，10分钟后到期，保留原权限。"


def script(context):
    obs = context["observations"]
    business = context["business"]
    if not obs:
        return dict(intent=business, queries=[dict(tool="people", query="Trusted emp")])
    person = obs[0]["items"][0]
    if len(obs) == 1:
        return dict(intent=business, queries=[dict(tool="personnel_context", ref=person["ref"])])
    data = obs[1]["items"][0]
    if data["data"]["blockers"]:
        return dict(intent=business, questions=["missing_evidence"])
    operation = (
        "offboarding"
        if business == "offboarding"
        else "temporary_access"
        if "临时授权" in context["user"]["content"]
        else "role_change"
    )
    handover = []
    for i, r in enumerate(data["data"]["resources"]):
        if r["requires_handover"] and operation != "temporary_access":
            if not r["candidates"]:
                return dict(intent=business, questions=["missing_evidence"])
            handover.append(dict(resource_index=i, candidate_index=0))
    return dict(
        intent=business,
        candidate=dict(action="prepare_" + business, evidence=[person["ref"], data["ref"]]),
        personnel_goal=dict(
            operation=operation,
            person=person["ref"],
            context=data["ref"],
            effective_text="现在",
            target_role_text="destination_engineer" if business == "role_change" else None,
            expires_text="10分钟后" if operation == "temporary_access" else None,
            handover=handover,
        ),
    )


async def investigate(c, operation="offboarding", model=None):
    model = model or ScriptedModel(script)
    install(c, model)
    sid = await new(c, "offboarding" if operation == "offboarding" else "role_change", who="hr")
    turn = dict(turn_key=str(uuid4()), expected_version=0, content=goal(operation))
    ok(await post(c, f"/{sid}/turns", turn, "hr"))
    result = ok(
        await post(c, f"/{sid}/runs", dict(turn_key=turn["turn_key"], expected_version=1), "hr")
    )
    # Paid envelopes include the schema and have the same fixed input-byte fence.
    size_check = ConfiguredModel(
        SimpleNamespace(
            planning_providers=[SimpleNamespace(name="size_check_only", model="no_network")]
        )
    )
    for context in model.contexts:
        size_check.envelope(context)
    return sid, result


async def propose(c, sid, request):
    return await post(
        c,
        f"/{sid}/proposals",
        dict(proposal_key=str(uuid4()), expected_version=1, request=request),
        "hr",
    )


async def check_candidate(c, operation):
    await setup(c, operation)
    before = c["store"].snapshot(c["tenant"])
    sid, result = await investigate(c, operation)
    assert result["status"] == "completed", result
    draft = result["result"]["decision"]["personnel_draft"]
    assert draft["evidence"] and draft["context_digest"]
    p = ok(await propose(c, sid, draft["request"]))
    assert p["preview"]["personnel"]["request"]["model_source"] == draft["request"]["model_source"]
    confirmation = ok(
        await post(
            c,
            f"/{sid}/confirmations",
            dict(
                confirmation_key=str(uuid4()),
                expected_version=2,
                revision=1,
                proposal_digest=p["proposal_digest"],
            ),
            "hr",
        )
    )
    cid = confirmation["confirmation_id"]
    submitted = ok(await post(c, f"/{sid}/submissions", dict(confirmation_id=cid), "hr", key=cid))
    assert submitted["request_ref"]["kind"] == "personnel"
    assert (
        ok(await post(c, f"/{sid}/submissions", dict(confirmation_id=cid), "hr", key=cid))
        == submitted
    )
    assert c["store"].snapshot(c["tenant"]) == before


async def test_offboarding_candidate_enters_trusted_proposal_without_business_writes(assets):
    await check_candidate(assets, "offboarding")


@pytest.mark.parametrize("operation", ["role_change", "temporary_access"])
async def test_transfer_candidate_enters_trusted_proposal_without_business_writes(
    closed, operation
):
    await check_candidate(closed, operation)


async def test_forged_candidate_and_out_of_scope_queries_are_rejected(assets):
    c = assets
    await setup(c)
    sid, result = await investigate(c)
    draft = result["result"]["decision"]["personnel_draft"]
    bad = deepcopy(draft["request"])
    bad["target_person_id"] = "back_emp"
    assert (await propose(c, sid, bad)).status_code == 422
    foreign = await c["client"].get(BASE + "/" + sid, headers=auth("emp"))
    assert foreign.status_code == 404

    async def denied(context):
        return dict(intent="offboarding", queries=[dict(tool="personnel_context", ref="e99.0")])

    _, result = await investigate(c, model=ScriptedModel(denied))
    assert result["status"] == "waiting" and not result["result"]["decision"]


async def test_business_switch_invalidates_old_confirmation_before_model_call(assets):
    c = assets
    await setup(c)
    model = ScriptedModel(script)
    sid, result = await investigate(c, model=model)
    p = ok(await propose(c, sid, result["result"]["decision"]["personnel_draft"]["request"]))
    confirmed = ok(
        await post(
            c,
            f"/{sid}/confirmations",
            dict(
                confirmation_key=str(uuid4()),
                expected_version=2,
                revision=1,
                proposal_digest=p["proposal_digest"],
            ),
            "hr",
        )
    )
    turn = dict(turn_key=str(uuid4()), expected_version=2, content="现在改为转岗")
    assert ok(await post(c, f"/{sid}/turns", turn, "hr"))["business_clarification"]
    response = await post(
        c, f"/{sid}/submissions", dict(confirmation_id=confirmed["confirmation_id"]), "hr"
    )
    assert response.status_code == 409
    result = ok(
        await post(c, f"/{sid}/runs", dict(turn_key=turn["turn_key"], expected_version=3), "hr")
    )
    assert result["status"] == "waiting" and len(model.contexts) == 3


async def test_template_change_invalidates_candidate_and_confirmation(closed):
    c = closed
    await setup(c, "role_change")
    sid, result = await investigate(c, "role_change")
    request = result["result"]["decision"]["personnel_draft"]["request"]
    proposal = ok(await propose(c, sid, request))
    async with c["service"].connection() as conn:
        await conn.execute(
            "UPDATE onboarding_templates SET version=version+1 "
            "WHERE tenant=%s AND job_role='destination_engineer'",
            (c["tenant"],),
        )
    response = await c["client"].get(BASE + f"/{sid}/runs/{result['turn_key']}", headers=auth("hr"))
    assert response.status_code == 200
    # The proposal already advanced the version: old run is stale and cannot refill fields.
    assert response.json()["status"] == "stale"
    assert (
        await c["client"].post(
            BASE + f"/{sid}/confirmations",
            headers=auth("hr"),
            json=dict(
                confirmation_key=str(uuid4()),
                expected_version=2,
                revision=1,
                proposal_digest=proposal["proposal_digest"],
            ),
        )
    ).status_code == 409


@pytest.mark.parametrize(
    "fault", ["wrong_business", "missing_context_evidence", "fake_receiver", "missing_handover"]
)
async def test_model_cannot_claim_unproven_personnel_proposal(assets, fault):
    c = assets
    await setup(c)

    def invalid(context):
        value = script(context)
        if value.get("personnel_goal"):
            if fault == "wrong_business":
                value["intent"] = "onboarding"
            elif fault == "missing_context_evidence":
                value["candidate"]["evidence"] = [value["personnel_goal"]["person"]]
            elif fault == "fake_receiver":
                value["personnel_goal"]["handover"][0]["candidate_index"] = 39
            else:
                value["personnel_goal"]["handover"] = []
        return value

    before = c["store"].snapshot(c["tenant"])
    _, result = await investigate(c, model=ScriptedModel(invalid))
    assert result["status"] == "waiting" and not result["result"]["decision"], result
    assert c["store"].snapshot(c["tenant"]) == before
