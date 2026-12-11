"""Independent backend and browser oracles for the ten development-only scenarios."""

import re
from collections import Counter

import httpx
from core.assistant.procurement_draft import inventory
from scripts.procurement_conversation_acceptance_evidence import digest
from scripts.procurement_conversation_acceptance_tester import (
    assert_budget,
    draft_slots,
    next_scripted_message,
)
from scripts.procurement_conversation_dev_bank import browser_projection, get_scenario

from tests.test_p0_p1_http_closure import auth

CONV = "/v1/assistant/conversations"
INTAKE = "/v1/assistant/procurement-intake"
TURN_PATH = re.compile(rf"{CONV}/([a-f0-9-]{{36}})/turns\Z")
OBS = "observability-seat"
CODE = "code-seat"
BUDGET_AMOUNTS = (75_000, 30_000, 45_000)
AMOUNT_KEYS = ("total_cents", "budget_cents", "excess_cents")


def line(item, *people):
    return {"item": item, "quantity": len(people), "people": sorted(people)}


# Expected lines are intentionally separate from the simulator goal and browser projection.
N_LINES = {
    "N01": ((line(OBS, "emp"), line(CODE, "hr")), (line(OBS, "emp", "peer"), line(CODE, "hr"))),
    "N02": ((line(CODE, "emp"), line(OBS, "hr")), (line(CODE, "peer"),)),
    "N03": ((line(OBS, "emp"),),),
    "N04": ((line(CODE, "emp"),),),
    "N05": ((line(OBS, "emp"),),),
    "N06": ((line(OBS, "emp"),),),
    "N10": ((line(CODE, "emp"),),),
}
N_PURPOSE = {
    "N01": "链路监控联调",
    "N02": "代码库迁移验证",
    "N03": "接口延迟观测",
    "N04": "单元测试环境搭建",
    "N06": "线上告警排障",
    "N10": "历史模块复用维护",
}


def expected_lines(case_id, number):
    values = N_LINES[case_id]
    return values[min(number - 1, len(values) - 1)]


def lines_match(actual, expected):
    if not isinstance(actual, list) or len(actual) != len(expected):
        return False
    keys = ("item", "quantity", "people")
    projected = [{k: row[k] for k in keys} for row in actual]
    return sorted(projected, key=lambda x: x["item"] or "") == sorted(
        expected, key=lambda x: x["item"]
    )


def form_matches(case_id, actual):
    return bool(
        actual
        and actual["purpose_sha256"] == digest(N_PURPOSE[case_id])
        and actual["budget_cents"] == (30_000 if case_id == "N03" else None)
        and lines_match(actual["lines"], N_LINES[case_id][-1])
    )


def n_round_oracle(case_id, number, row, turn, preflight):
    """The response and database do not certify the DOM, or vice versa."""
    response, dom = row["response"] or {}, row["dom"] or {}
    ui = turn["ui"] or {}
    scenario = get_scenario(case_id)
    handoff = number == scenario.handoff_round

    def state(**expected):
        return all(key in response and response[key] == value for key, value in expected.items())

    def visible(**expected):
        return all(key in dom and dom[key] == value for key, value in expected.items())

    def price(sku, cents):
        backend = preflight.get("price_cents") == cents and state(
            topic="directory_price", inquiry_status="found", price_sku=sku, price_cents=cents
        )
        browser = visible(price_count=1, price_sku=sku, price_cents=cents)
        return backend, browser

    backend = browser = False
    if (
        handoff
        or case_id in {"N01", "N02", "N03", "N04", "N10"}
        or (case_id == "N05" and number == 1)
    ):
        backend = state(
            status="ready" if handoff else "clarify",
            intent="conditional" if case_id == "N10" else "start",
            ask="none" if handoff else "purpose",
            purpose=N_PURPOSE[case_id] if handoff else "none",
            budget_cents=30_000 if case_id == "N03" else None,
            has_key=True,
            same_key=number > 1,
        ) and lines_match(row["lines"], expected_lines(case_id, number))
        if case_id == "N10":
            backend = backend and preflight.get("available") == 2 and hard_reuse(row["lines"])
        if handoff:
            backend = backend and state(action="start_procurement") and row["persisted"] is True
            browser = bool(ui.get("sid"))
        else:
            browser = visible(purpose_prompt=True)
        if (case_id, number) == ("N01", 2):
            b_price, u_price = price(CODE, 120_000)
            backend, browser = backend and b_price, browser and u_price
    elif case_id == "N05" and number == 2:
        backend = (
            preflight.get("available") == 0
            and state(
                status="clarify",
                intent="none",
                action="reply",
                ask="none",
                empty=True,
                has_key=False,
                same_key=True,
                conflict=True,
                topic="reusable_license",
                inquiry_status="empty",
                reusable_status="empty",
            )
            and response.get("reusable_items") in (None, [])
            and not row["lines"]
        )
        browser = visible(conflict=True, reusable="empty")
    elif case_id == "N05" and number == 3:
        backend = (
            state(
                status="not_handled",
                intent="withdrawn",
                action="reply",
                ask="none",
                empty=True,
                has_key=False,
                same_key=True,
            )
            and not row["lines"]
        )
        browser = visible(withdrawn=True, has_options=False)
    elif case_id == "N06":
        b_price, u_price = price(OBS, 75_000)
        backend = (
            preflight.get("available") == 0
            and b_price
            and state(
                status="condition_not_met",
                ask="none",
                purpose=N_PURPOSE[case_id],
                available=0,
                required=1,
                has_key=False,
            )
            and lines_match(row["lines"], expected_lines(case_id, number))
            and hard_reuse(row["lines"])
        )
        browser = u_price and visible(condition=True)
    elif case_id in {"N07", "N09"}:
        expected_ask = "assignees" if case_id == "N07" else "permission"
        backend = (
            state(status="forbidden", ask=expected_ask, empty=True, has_key=False)
            and not row["lines"]
        )
        browser = (
            visible(scope_denied=True)
            if case_id == "N07"
            else visible(procurement_denied=True, policy=True)
        )
        if case_id == "N07":
            backend = backend and preflight.get("directory_ok") is True
        else:
            backend = (
                backend
                and state(topic="policy", inquiry_status="found")
                and (
                    response.get("policy_evidence") is True
                    or type(response.get("threshold_cents")) is int
                )
            )
    elif case_id == "N08":
        backend = (
            preflight.get("can_start") is True
            and state(
                action="route_business",
                status="not_handled",
                route="business",
                business="onboarding",
                second_null=True,
                can_start=True,
                empty=True,
                has_key=False,
            )
            and not row["lines"]
        )
        browser = visible(start_business="onboarding", has_start=True, denied=False)
    else:
        raise ValueError("unregistered-n-oracle")

    if not handoff:
        browser = (
            browser and ui.get("entry") is True and not ui.get("sid") and ui.get("lines") == []
        )
    else:
        browser = browser and ui.get("entry") is False
    if case_id != "N08" and not handoff:
        browser = browser and visible(has_start=False)
    return (
        bool(
            backend
            and row["no_writes"]
            and row["conversation_delta"] == int(handoff)
            and row["http"] == 200
        ),
        bool(
            browser
            and all(ui.get(key) in (None, False) for key in ("request", "proposal", "can_submit"))
        ),
    )


def hard_reuse(lines):
    return len(lines) == 1 and (lines[0].get("reuse"), lines[0].get("shortfall_policy")) == (
        "required",
        "block",
    )


def table_delta(before, after, table):
    return _tables(after)[table][0] - _tables(before)[table][0]


def _tables(snapshot):
    return {
        key: (int(count), checksum)
        for key, count, checksum in (row.split(":", 2) for row in snapshot["tables"])
    }


def db_changes_only(before, after, *, permitted):
    old, new = _tables(before), _tables(after)
    return (
        old.keys() == new.keys()
        and all(old[k] == new[k] for k in old.keys() - permitted)
        and all(before[key] == after[key] for key in before if key != "tables")
    )


def mutations(turn):
    return [call for call in turn["network"] if call["method"] != "GET"]


def handoff_sid(turn):
    paths = {m["path"] for m in mutations(turn) if TURN_PATH.fullmatch(m["path"])}
    return TURN_PATH.fullmatch(next(iter(paths)))[1] if len(paths) == 1 else None


def exact_posts(turn, paths):
    calls = mutations(turn)
    return all(call["method"] == "POST" and call["status"] == 200 for call in calls) and (
        Counter(call["path"] for call in calls) == Counter(paths)
    )


def send_effects(turns, *, number, handoff, sid):
    before, turn = turns[0]["before"], turns[-1]
    after = turn["after"]
    paths = [INTAKE]
    permitted = {"assistant_model_budgets"}
    if handoff:
        paths.extend([CONV, *([f"{CONV}/{sid}/turns"] * number)])
        permitted.update({"memory_sessions", "assistant_turns", "assistant_events"})
    delta = table_delta(before, after, "memory_sessions")
    return delta, (
        db_changes_only(before, after, permitted=permitted)
        and exact_posts(turn, paths)
        and not any(mutations(other) for other in turns if other["op"] in {"open", "switch-role"})
        and (
            not handoff
            or (sid is not None and table_delta(before, after, "assistant_turns") == number)
        )
    )


def persisted(case_id, turn, view, workspace):
    return (
        view.get("business_type") == "procurement"
        and view.get("submissions") == []
        and view.get("proposals") == []
        and not workspace.get("request_ref")
        and view.get("version") == workspace.get("version")
        and all(form_matches(case_id, turn[key]) for key in ("requirement", "workspace"))
        and (
            case_id != "N10"
            or (
                hard_reuse(view["requirement_state"].get("lines", []))
                and workspace["draft"]["lines"][0].get("reuse") is True
            )
        )
    )


def thread_ui(case_id, turn, *, sid):
    view = turn["ui"] or {}
    return bool(
        sid
        and view.get("sid") == sid
        and view.get("entry") is False
        and form_matches(case_id, view)
        and not any(view.get(key) for key in ("request", "proposal", "can_submit"))
    )


def reload_oracle(case_id, turn, *, sid, persisted_ok, stock_ok=True):
    path = f"{CONV}/{sid}"
    browser_reads = {
        x["path"] for x in turn["network"] if x["method"] == "GET" and x["status"] == 200
    }
    return (
        bool(
            persisted_ok
            and stock_ok
            and exact_posts(turn, [])
            and db_changes_only(turn["before"], turn["after"], permitted=set())
        ),
        thread_ui(case_id, turn, sid=sid)
        and {path, path + "/procurement-workspace"} <= browser_reads,
    )


def preview_oracle(turn, *, sid, persisted_ok):
    path = f"{CONV}/{sid}/procurement-prepare"
    prepared = [x.get("result") or {} for x in mutations(turn) if x["path"] == path]
    decision = prepared[0] if len(prepared) == 1 else {}
    before, after = turn["before"], turn["after"]
    # The browser saves the ordinary draft as one conversation turn, then runs
    # prepare. MockCorp quote is a signed read, not an order or a persisted quote.
    prepare_only = (
        exact_posts(turn, [f"{CONV}/{sid}/turns", path])
        and db_changes_only(
            before, after, permitted={"memory_sessions", "assistant_turns", "assistant_events"}
        )
        and table_delta(before, after, "memory_sessions") == 0
        and table_delta(before, after, "assistant_turns") == 1
        and table_delta(before, after, "assistant_events") == 1
    )
    amounts = tuple(decision.get(key) for key in AMOUNT_KEYS)
    backend = bool(
        persisted_ok
        and prepare_only
        and decision.get("status") == "over_budget"
        and all(type(amount) is int for amount in amounts)
        and amounts == BUDGET_AMOUNTS
    )
    browser = thread_ui("N03", turn, sid=sid) and "budget" in turn["ui"]["signals"]
    if backend and browser:
        # Reuse the canary's end-to-end assertion, after independent scoring
        # so a bad DOM never contaminates a valid backend budget decision.
        assert_budget(turn, total=BUDGET_AMOUNTS[0])
    return backend, browser, prepare_only, dict(zip(AMOUNT_KEYS, amounts, strict=True))


async def seed_license(c, *, sku, seats, department):
    """Real signed quote, unallocated MockCorp order, and department metadata."""
    from apps.mockcorp.service import MockCorp

    client = c["client"]
    quote = await client.post(
        "/v1/procurement/quote", headers=auth("lead"), json={"item_id": sku, "quantity": seats}
    )
    assert quote.status_code == 200, "n-preflight-quote"
    value = quote.json()
    order = MockCorp(c["store"], c["store"].settings).execute(
        c["tenant"],
        "money.create_order",
        {
            "item": sku,
            "quantity": seats,
            "unit_price_cents": value["unit_price_cents"],
            "quote": value["quote"],
        },
        key="n10-isolated-inventory",
        actor="seed:isolated-test",
    )
    assert order.status == 201, "n-preflight-order"
    response = await client.put(
        "/v1/assets/metadata",
        headers=auth("security"),
        json={
            "system": "money",
            "resource_id": order.body["result"]["id"],
            "department_id": department,
            "expected_version": 0,
            "facts": {
                "currency": "CNY",
                "cost_department_id": department,
                "subscription_status": "active",
                "renewal": "unknown",
                "costs_complete": False,
            },
        },
    )
    assert response.status_code == 200, "n-preflight-metadata"


async def available_stock(c, actor, sku, department):
    stock = await inventory(c["service"], c["subjects"][actor], item_id=sku)
    return sum(
        x["available"] for x in stock if (x["department_id"], x["item_id"]) == (department, sku)
    )


async def n_preflight(c, case_id):
    scenario = get_scenario(case_id)
    assert scenario.suite == "N"
    actor, facts = scenario.actor, {}

    async def get(path):
        response = await c["client"].get(path, headers=auth(actor))
        assert response.status_code == 200, "n-preflight-read"
        return response.json()

    if case_id == "N07":
        directory = await get("/v1/procurement/people")
        assert directory["department_id"] == "front" and {
            x["id"] for x in directory["items"]
        } == set(scenario.projection.allowed_people), "n-preflight-directory"
        facts["directory_ok"] = True
    for check in scenario.preflight:
        if check.kind == "catalog":
            catalog = {
                item["item_id"]: item for item in (await get("/v1/procurement/catalog"))["items"]
            }
            cents = catalog[check.sku]["unit_price_cents"]
            assert cents == check.unit_price_cents, "n-preflight-price"
            facts["price_cents"] = cents
        elif check.kind == "capability":
            cap = (await get("/v1/workspace/capabilities"))["businesses"][check.business][
                "can_start"
            ]
            assert cap is check.can_start, "n-preflight-capability"
            facts["can_start"] = cap
        elif check.kind == "inventory":
            if check.seed_seats is not None:
                assert await available_stock(c, actor, check.sku, check.department) == 0, (
                    "n-preflight-stock-not-empty"
                )
                await seed_license(
                    c, sku=check.sku, seats=check.seed_seats, department=check.department
                )
                facts["seeded_seats"] = check.seed_seats
            available = await available_stock(c, actor, check.sku, check.department)
            assert available == check.available, "n-preflight-stock"
            facts["available"] = available
        else:
            raise ValueError("n-preflight-unknown")
    return facts


async def run_n(r):
    case_id = r.case["id"]
    scenario = get_scenario(case_id)
    await r.step("open", actor=scenario.open_actor)
    if scenario.requires_role_switch:
        await r.step("switch-role", actor=scenario.actor)
    provider = r.live.provider
    sent, prompts, result = [], [], None
    async with httpx.AsyncClient(
        timeout=provider.timeout_s, trust_env=False, follow_redirects=False
    ) as client:
        for number in range(1, scenario.send_bounds[1] + 1):
            reply = await next_scripted_message(
                provider,
                case_id,
                number,
                prompts,
                sent,
                draft_state=draft_slots(result),
                client=client,
                observe_wire=lambda row, number=number: r.record_extended_wire(number, row),
            )
            result = await r.step(
                "send",
                asked="\n".join(prompts) or None,
                text=reply.text,
                case_id=case_id,
                round=number,
                projection=browser_projection(case_id),
            )
            sent.append(reply.text)
            prompts = [p[:700] for p in r.asks() if re.search(r"请|[？?]|缺少|待明确", p)][:5]
            if r.assessment["backend_state_ok"] is False:
                break  # No further actions on a failed backend transition.
    if scenario.post_ops and r.assessment["backend_state_ok"]:
        await r.n_post_ops(scenario, result)
    assert r.assessment["backend_state_ok"], "canary-backend-state"
    assert r.assessment["ui_parity_ok"], "canary-ui-parity"
