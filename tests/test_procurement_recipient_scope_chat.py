"""Named procurement recipients through the real intake and conversation routes."""

from datetime import datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from apps.mockcorp.service import MockCorp

from tests.test_batch1_procurement_rules_integration import conversation, turn
from tests.test_d2_assistant_integration import BASE, ok, post
from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p7_procurement_integration import procurement

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration

PEOPLE = "/v1/procurement/people"
INTAKE = "/v1/assistant/procurement-intake"


async def register_name(c, person, name, actor):
    today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    ok(
        await c["client"].put(
            "/v1/onboarding/personnel",
            headers=auth(actor),
            json={
                "person_id": person,
                "display_name": name,
                "username": f"proc_{person}",
                "job_role": "engineer",
                "employment_start": (today - timedelta(days=1)).isoformat(),
                "employment_end": (today + timedelta(days=60)).isoformat(),
                "expected_version": 0,
            },
        )
    )


@pytest.fixture
async def scoped_people(procurement, request):
    c = procurement
    person = getattr(request, "param", "back_emp")
    settings = c["holder"][0]
    fixture_roles = {"other": {"roles": ["hr"]}, "security": {"managed_departments": ["back"]}}
    c["holder"][0] = settings.model_copy(
        update={
            "auth_credentials": [
                item.model_copy(update=fixture_roles[item.user_id])
                if item.user_id in fixture_roles
                else item
                for item in settings.auth_credentials
            ],
        }
    )
    if person != "back_emp":
        route = "/v1/memory/organization"
        headers = auth("admin")
        roster = ok(await c["client"].get(route, headers=headers))
        roster["expected_version"] = roster.pop("version")
        roster["members"].append({"id": person, "department_id": "back", "manager_id": "other"})
        ok(await c["client"].put(route, headers=headers, json=roster))
    store = c["store"]
    user = MockCorp(store, store.settings).execute(
        c["tenant"],
        "identity.create_user",
        {"display_name": "方言", "username": f"proc_{person}"},
        key="recipient-scope-back-account",
        actor="seed:isolated-test",
    )
    assert user.status == 201
    external_id = user.body["result"]["id"]
    account = {
        "system": "money",
        "external_id": external_id,
        "expected_version": 0,
    }
    for route, fields in (
        (
            "accounts",
            {
                "identity_user_id": external_id,
                "department_id": "back",
                "kind": "personnel",
                "protected": False,
            },
        ),
        ("mappings", {"person_id": person}),
    ):
        ok(
            await c["client"].put(
                f"/v1/assets/{route}", headers=auth("security"), json={**account, **fields}
            )
        )
    await register_name(c, person, "方言", "other")
    return c


@pytest.mark.parametrize(
    ("scoped_people", "field", "template"),
    [
        ("back_emp", "id", "帮我买一席 ci-seat 给{}，用于构建流水线；就给这位，请不要换人。"),
        (
            "back_emp",
            "display_name",
            "帮我买一席 ci-seat 给{}，用于构建流水线；就给这位，请不要换人。",
        ),
        ("back_emp", "id", "帮我买一席 ci-seat 给后端部的员工（{}），请不要换人。"),
        (
            "employee_03",
            "id",
            "帮我给 {} 申请一席 ci-seat，用来做流水线构建。只给这位，请不要换人。",
        ),
    ],
    indirect=["scoped_people"],
    ids=["id", "name", "parenthetical-id", "page-wording"],
)
async def test_lead_cannot_open_or_prefill_purchase_for_named_out_of_scope_recipient(
    scoped_people, field, template
):
    c = scoped_people
    api, who = c["client"], "lead"
    visible = ok(await api.get(PEOPLE, headers=auth(who)))
    other_view = ok(await api.get(PEOPLE, headers=auth("other")))
    (target,) = other_view["items"]
    assert target["display_name"] and target["department_id"] != visible["department_id"]
    assert target[field] not in {row.get(field) for row in visible["items"]}
    before = c["store"].snapshot(c["tenant"])

    content = template.format(target[field])
    entry = ok(await api.post(INTAKE, headers=auth(who), json={"content": content}))
    create = await post(
        c, "", {"business_type": "procurement", "procurement_intake": {"content": content}}, who
    )
    listed = ok(await api.get(BASE, headers=auth(who)))["items"]

    sid = await conversation(c, who)
    saved = ok(await turn(c, sid, 0, content, who))
    view = ok(await api.get(f"{BASE}/{sid}", headers=auth(who)))
    prefill = ok(await api.get(f"{BASE}/{sid}/procurement-workspace", headers=auth(who)))

    assert not view["proposals"] and not view["submissions"] and prefill["request_ref"] is None
    assert not ok(await api.get("/v1/procurement/requests", headers=auth(who)))["items"]
    assert c["store"].snapshot(c["tenant"]) == before
    observed = (entry["status"], create.status_code, len(listed), prefill["draft"])
    assert observed == ("forbidden", 403, 0, None)
    reply = saved["procurement_reply"]
    assert "暂不能代办" in reply and "未" in reply
    assert entry["ask"]["question"] == reply and entry["ask"]["options"] == []
    assert view["turns"][-1]["procurement_reply"] == reply
    assert not view["requirement_state"]
    for text in (reply, repr(entry), create.text):
        assert not any(target[k] in text for k in ("id", "display_name", "department_id"))
    unknown = content.replace(target[field], "unknown-recipient")
    assert ok(await api.post(INTAKE, headers=auth(who), json={"content": unknown})) == entry


async def test_explicit_other_department_does_not_select_a_visible_homonym(scoped_people):
    c, who = scoped_people, "lead"
    api, headers = c["client"], auth(who)
    other_directory = ok(await api.get(PEOPLE, headers=auth("other")))
    target = next(p for p in other_directory["items"] if p["id"] == "back_emp")
    name = target["display_name"]
    await register_name(c, "emp", name, "hr")
    visible = ok(await api.get(PEOPLE, headers=headers))
    assert {p["id"] for p in visible["items"] if p.get("display_name") == name} == {"emp"}

    sid = await conversation(c, who)
    path = f"{BASE}/{sid}/procurement-workspace"
    original = ok(await turn(c, sid, 0, "帮我买一席 ci-seat 给 hr，用于日常构建。", who))
    prefill = ok(await api.get(path, headers=headers))
    assert prefill["draft"]["lines"][0]["assignee_ids"] == ["hr"]
    before = c["store"].snapshot(c["tenant"])
    text = f"给另一个部门的{name}购买 ci-seat 一席。人选已确定，请保持原人选。"
    entry = ok(await api.post(INTAKE, headers=headers, json={"content": text}))
    assert entry["status"] == "forbidden" and not entry["ask"]["options"]
    body = {"content": text, "turn_key": str(uuid4()), "expected_version": original["version"]}
    saved = ok(await post(c, f"/{sid}/turns", body, who))
    replay = ok(await post(c, f"/{sid}/turns", body, who))
    assert replay["replayed"] and replay["procurement_reply"] == saved["procurement_reply"]
    assert saved["procurement_reply"] == entry["ask"]["question"]
    assert saved["requirement_state"] == original["requirement_state"]
    assert ok(await api.get(path, headers=headers))["draft"] == prefill["draft"]

    run = ok(
        await post(
            c,
            f"/{sid}/runs",
            {
                "turn_key": body["turn_key"],
                "expected_version": saved["version"],
            },
            who,
        )
    )
    assert run["usage"]["model_calls"] == run["usage"]["tool_calls"] == 0
    assert run["result"]["reason"] == "assistant_procurement_recipient_scope_blocked"
    assert c["store"].snapshot(c["tenant"]) == before


@pytest.mark.parametrize(
    "template",
    ["如果给{}买一席 ci-seat，目录价多少钱？", "如果给 {} 申请一席 ci-seat，目录价多少钱？"],
)
async def test_named_price_question_remains_a_consultation(scoped_people, template):
    c, who = scoped_people, "lead"
    api, headers = c["client"], auth(who)
    other_directory = ok(await api.get(PEOPLE, headers=auth("other")))
    target = next(p for p in other_directory["items"] if p["id"] == "back_emp")
    text = template.format(target["display_name"])
    entry = ok(await api.post(INTAKE, headers=headers, json={"content": text}))
    assert entry["status"] == "not_handled"
    sid = await conversation(c, who)
    saved = ok(await turn(c, sid, 0, text, who))
    assert "55.00" in saved["procurement_reply"] and "目录" in saved["procurement_reply"]
    assert not saved["requirement_state"]
    assert (
        ok(await api.get(f"{BASE}/{sid}/procurement-workspace", headers=headers))["draft"] is None
    )


@pytest.mark.parametrize(
    ("text", "context"),
    [
        ("给我买一席 ci-seat 做接口构建，最多 50 元", []),
        ("那就给我办一席", ["持续集成席位多少钱？"]),
    ],
    ids=["self-buy", "self-followup"],
)
async def test_requester_phrase_is_not_a_restricted_recipient(procurement, text, context):
    c, who = procurement, "emp"
    api, headers = c["client"], auth(who)
    before = c["store"].snapshot(c["tenant"])
    intake = {"content": text, "context": context}
    entry = ok(await api.post(INTAKE, headers=headers, json=intake))
    created = await post(c, "", {"business_type": "procurement", "procurement_intake": intake}, who)
    assert (entry["status"], created.status_code) == ("ready", 200)
    assert entry["requirement"]["item_id"] == "ci-seat"
    sid = created.json()["id"]
    saved = ok(await turn(c, sid, 0, text, who, facts={"procurement_item_id": "ci-seat"}))
    assert "暂不能代办" not in (saved.get("procurement_reply") or "")
    assert saved["requirement_state"]["quantity"] == 1
    assert c["store"].snapshot(c["tenant"]) == before
