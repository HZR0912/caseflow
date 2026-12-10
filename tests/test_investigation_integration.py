"""HTTP investigation and D2 write boundaries over PostgreSQL and real OPA."""

import asyncio
import hashlib
import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
import respx
from apps.api.assistant import router
from apps.api.policies import corpus
from apps.api.settings import get_settings
from core.assistant.service import Conversations
from core.graph.approval_service import ApprovalService, digest
from core.procurement.policy import publish_threshold
from core.rag.ingest import with_context_prefixes
from core.rag.store import PolicyStore
from core.tools.payload import PlanCipher
from cryptography.fernet import Fernet
from pydantic import SecretStr

from tests.test_d2_assistant_integration import BASE, new, ok, post
from tests.test_investigation_subgraph import (
    ADD,
    CATALOG,
    MODEL_URL,
    _seed,
    call,
    completion,
    model,
)
from tests.test_p0_p1_http_closure import auth
from tests.test_readonly_tools import SUPPLIER, live, opa_server

__all__ = ["live", "opa_server"]
pytestmark = pytest.mark.integration
WHO = "lead"
TEXT = (
    "如果 ci-seat 可复用空席足够 2 席且不超过部门预算阈值就帮 emp 起草 1 席，用于研发，"
    "否则查采购审批制度"
)
NEW_ONLY = "如果 ci-seat 低于部门预算阈值就帮 emp 起草 1 席，用于研发，否则查采购审批制度"
OBS_CHANGED = "assistant_observation_changed_new_proposal_required"
CONDITION_NOT_MET = "assistant_procurement_condition_not_met"
SECOND_SKU = "editor-seat"
SECOND_TEXT = TEXT.replace("ci-seat", SECOND_SKU).replace(" emp ", " peer ")


@pytest_asyncio.fixture
async def investigation_api(live):
    app, original, subjects = live
    tenant = subjects[WHO].tenant
    await _seed(original, tenant, 3)
    async with original.connection() as conn:
        await conn.execute(
            'UPDATE mockcorp_asset_metadata SET data=data || \'{"cost_department_id":"front"}\' '
            "WHERE tenant=%s AND resource_id='front-1'",
            (tenant,),
        )
        await conn.execute(
            "UPDATE mockcorp_state SET state=jsonb_set(state,"
            "'{orders,front-1,refunded_cents}', '0') WHERE tenant=%s",
            (tenant,),
        )
    config = model().settings
    settings = app.state.settings.model_copy(
        update={
            "assistant_model_enabled": True,
            "assistant_budget_unlimited": True,
            "assistant_round_usd": 0.05,
            "planning_providers": config.planning_providers,
            "provider_grant_secret": SecretStr("test-preview-signing-key-" * 3),
            "auth_credentials": [
                *app.state.settings.auth_credentials,
                app.state.settings.auth_credentials[0].model_copy(
                    update={
                        "token_sha256": hashlib.sha256(b"lead").hexdigest(),
                        "user_id": WHO,
                        "role": "team_lead",
                    }
                ),
            ],
        }
    )
    service = ApprovalService(
        original.url,
        original.policy,
        pool=original.pool,
        cipher=PlanCipher(Fernet.generate_key().decode()),
        approvers_provider=original.approvers_provider,
    )
    app.include_router(router)
    app.state.approvals = service
    app.state.settings = settings
    app.dependency_overrides[get_settings] = lambda: settings
    async with (
        PolicyStore(service.url) as store,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://caseflow"
        ) as api,
    ):
        app.state.policy_store = store
        chunks, _ = corpus()
        await store.ingest(with_context_prefixes(list(chunks.values())), embed=False)
        yield dict(client=api, service=service, tenant=tenant, app=app, subject=subjects[WHO])


def turn_body(text=TEXT, version=0):
    return {"turn_key": str(uuid4()), "expected_version": version, "content": text}


async def send_turn(c, sid, body):
    return await post(c, f"/{sid}/turns", body, WHO)


def replay(c, router, *, quote_price=5500, with_second=False):
    router.post(c["app"].state.opa_decision_url).pass_through()
    items = [CATALOG]
    if with_second:
        items.append({**CATALOG, "item_id": SECOND_SKU, "name": "Editor Seat"})
    catalog = router.get(SUPPLIER).respond(json={"items": items})
    expires = datetime.now(UTC) + timedelta(hours=1)
    quote = dict(
        quote="supplier-opaque-quote",
        item_id="ci-seat",
        name=CATALOG["name"],
        vendor=CATALOG["vendor"],
        quantity=1,
        unit_price_cents=quote_price,
        total_cents=quote_price,
        currency="CNY",
        catalog_version="fixture-v1",
        available_seats=99,
        valid_until=expires.isoformat(),
        purpose="procurement_quote_v1",
        tenant=c["tenant"],
        expires_at=int(expires.timestamp()),
    )
    issue = router.post("http://supplier.test/v1/money/quotes").respond(json=quote)
    router.post("http://supplier.test/v1/money/quotes/confirm").respond(json=quote)

    def preview(request):
        assert request.headers["X-Caseflow-Preview-Authorization"]
        return httpx.Response(
            200,
            json={
                "dry_run": True,
                "ok": True,
                "steps": [
                    {"step_id": step["id"], "status": "ok"}
                    for step in json.loads(request.content)["steps"]
                ],
            },
        )

    router.post("http://supplier.test/v1/preview").mock(side_effect=preview)
    return catalog, issue


def model_replay(router, *, recipient="emp", reuse=True, budget=None, item="ci-seat"):
    calls = [
        call("read_catalog", json.dumps({"query": item}), "catalog"),
        call("read_budget_threshold", "{}", "threshold"),
        call("read_authorized_people", json.dumps({"query": recipient}), "person"),
    ]
    if reuse:
        calls.append(call("read_reusable_licenses", json.dumps({"item_id": item}), "stock"))
    meta = {"op": "set_draft_meta", "purpose": "研发"}
    if budget is not None:
        meta["budget_cents"] = budget
    draft = {
        **ADD,
        "item_id": item,
        "recipients": [recipient],
        "reuse_mode": "preferred" if reuse else "none",
    }

    def respond(request):
        envelope = json.loads(request.content)
        if "tools" not in envelope:
            return completion(proposal={"schema_version": 2, "ops": [draft, meta]})
        if any(message["role"] == "tool" for message in envelope["messages"]):
            return completion()
        return completion(calls=calls)

    return router.post(MODEL_URL).mock(side_effect=respond)


async def publish(c, cents):
    async with c["service"].connection() as conn:
        await publish_threshold(
            conn, c["tenant"], threshold_cents=cents, reason="test", actor="test"
        )


async def stock(c, quantity):
    # Simulate an independent supplier stock change without changing our one-seat allocation.
    async with c["service"].connection() as conn:
        await conn.execute(
            "UPDATE mockcorp_state SET state=jsonb_set(state,'{orders,front-1,quantity}', "
            "to_jsonb(%s::int)) WHERE tenant=%s",
            (quantity, c["tenant"]),
        )


async def counts(c, sid):
    async with c["service"].connection() as conn:
        return await (
            await conn.execute(
                "SELECT (SELECT count(*) FROM assistant_proposals WHERE session_id=%s) "
                "AS proposals, (SELECT count(*) FROM assistant_confirmations WHERE session_id=%s) "
                "AS confirmations, "
                "(SELECT count(*) FROM assistant_submissions WHERE session_id=%s) AS submissions, "
                "(SELECT count(*) FROM approval_requests WHERE tenant=%s) AS approvals",
                (sid, sid, sid, c["tenant"]),
            )
        ).fetchone()


async def prepared_body(c, sid, version, *, reuse=True):
    saved = ok(
        await send_turn(
            c,
            sid,
            {
                **turn_body("保存采购草稿", version),
                "facts": {
                    "procurement_draft": json.dumps(
                        {
                            "purpose": "研发",
                            **({"exception_reason": "研发项目需要采购"} if not reuse else {}),
                            "lines": [
                                {
                                    "item_id": "ci-seat",
                                    "quantity": 1,
                                    "assignee_ids": ["emp"],
                                    "reuse": reuse,
                                }
                            ],
                        }
                    )
                },
            },
        )
    )
    version = saved["version"]
    ready = ok(await post(c, f"/{sid}/procurement-prepare", {"expected_version": version}, WHO))
    assert ready["status"] == "ready", ready
    return {"proposal_key": str(uuid4()), "expected_version": version, "request": ready["request"]}


async def confirm(c, sid, proposal):
    return await post(
        c,
        f"/{sid}/confirmations",
        {
            "confirmation_key": str(uuid4()),
            "expected_version": proposal["version"],
            "revision": proposal["revision"],
            "proposal_digest": proposal["proposal_digest"],
        },
        WHO,
    )


async def submit(c, sid, confirmation, key):
    return await post(
        c, f"/{sid}/submissions", {"confirmation_id": confirmation["confirmation_id"]}, WHO, key
    )


def rejected(response, detail):
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == detail


async def test_lock_is_free_while_model_waits_and_stale_turn_cannot_commit(investigation_api):
    c = investigation_api
    sid = await new(c, "procurement", WHO)
    entered, release = asyncio.Event(), asyncio.Event()

    async def pause(_):
        entered.set()
        await release.wait()
        return completion()

    with respx.mock(assert_all_called=False) as routes:
        catalog, quotes = replay(c, routes)
        routes.post(MODEL_URL).mock(side_effect=pause)
        pending = asyncio.create_task(send_turn(c, sid, turn_body()))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            async with c["service"].connection() as conn, conn.transaction():
                acquired = await (
                    await conn.execute(
                        "SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0)) AS ok",
                        ("assistant:" + sid,),
                    )
                ).fetchone()
                assert acquired["ok"]
            winner = ok(await asyncio.wait_for(send_turn(c, sid, turn_body("好")), 5))
            assert winner["version"] == 1 and "investigation" not in winner
        finally:
            release.set()
            stale = await pending
        rejected(stale, "assistant_version_conflict_reload_required")
        assert not catalog.called and not quotes.called
    view = ok(await c["client"].get(f"{BASE}/{sid}", headers={"Authorization": "Bearer lead"}))
    assert [row["turn_key"] for row in view["turns"]] == [winner["turn_key"]]


async def test_turn_key_replay_returns_same_sealed_evidence(investigation_api):
    c = investigation_api
    sid = await new(c, "procurement", WHO)
    body = turn_body()
    with respx.mock(assert_all_called=False) as routes:
        catalog, quotes = replay(c, routes)
        provider = model_replay(routes)
        first = ok(await send_turn(c, sid, body))
        again = ok(await send_turn(c, sid, body))
        rejected(
            await send_turn(c, sid, {**body, "content": "另一个请求"}),
            "assistant_turn_key_payload_mismatch",
        )
        assert first["replayed"] is False and again["replayed"] is True
        assert first["requirement_state"]["lines"][0]["quantity"] == 1
        assert first["investigation"] == again["investigation"]
        assert set(first["investigation"]) == {
            "condition_trace",
            "evidence_refs",
            "budget_exhausted",
            "budget_reason",
        }
        assert {t["outcome"] for t in first["investigation"]["condition_trace"]} == {"true"}
        assert provider.call_count == 3 and catalog.call_count == 1 and not quotes.called
    async with c["service"].connection() as conn:
        saved = await (
            await conn.execute(
                "SELECT content FROM assistant_turns WHERE session_id=%s AND turn_key=%s",
                (sid, body["turn_key"]),
            )
        ).fetchone()
    subject = c["subject"]
    turn = Conversations(c["service"]).open(subject, sid, saved["content"])
    assert turn["investigation"] == first["investigation"]
    assert "requested_draft_quote" not in turn


@pytest.mark.parametrize("stage", ["propose", "confirm", "submit"])
@pytest.mark.parametrize("drift", ["threshold", "stock"])
async def test_drift_never_creates_a_partial_write(investigation_api, stage, drift):
    c = investigation_api
    sid = await new(c, "procurement", WHO)
    await publish(c, 6000)
    with respx.mock(assert_all_called=False) as routes:
        replay(c, routes)
        model_replay(routes)
        turn = ok(await send_turn(c, sid, turn_body()))
        body = await prepared_body(c, sid, turn["version"])
        if stage != "propose":
            proposal = ok(await post(c, f"/{sid}/proposals", body, WHO))
        if stage == "submit":
            confirmation = ok(await confirm(c, sid, proposal))
        before = await counts(c, sid)
        if drift == "threshold":
            await publish(c, 6000)  # Same cents, different immutable version.
        else:
            await stock(c, 1)  # Still allocates the same one seat, but now below the user's 2.
        if stage == "propose":
            result = await post(c, f"/{sid}/proposals", body, WHO)
        elif stage == "confirm":
            result = await confirm(c, sid, proposal)
        else:
            result = await submit(c, sid, confirmation, str(uuid4()))
        rejected(result, OBS_CHANGED if drift == "threshold" else CONDITION_NOT_MET)
        assert await counts(c, sid) == before


async def test_still_sufficient_stock_and_committed_key_survive_drift(investigation_api):
    c = investigation_api
    sid = await new(c, "procurement", WHO)
    with respx.mock(assert_all_called=False) as routes:
        replay(c, routes)
        model_replay(routes)
        first = ok(await send_turn(c, sid, turn_body()))
        readonly = ok(await send_turn(c, sid, turn_body("好", first["version"])))
        body = await prepared_body(c, sid, readonly["version"])
        proposal = ok(await post(c, f"/{sid}/proposals", body, WHO))
        async with c["service"].connection() as conn:
            row = await Conversations(c["service"]).proposal_row(conn, sid, proposal["revision"])
        payload = Conversations(c["service"]).open(c["subject"], sid, row["payload"])
        assert {p["kind"] for p in payload["preconditions"]} == {
            "min_available",
            "below_approval_threshold",
        }
        assert row["digest"] == digest(
            {"business": "procurement", "payload": payload, "binding": row["binding"]}
        )
        await stock(c, 2)
        confirmation = ok(await confirm(c, sid, proposal))
        key = str(uuid4())
        result = ok(await submit(c, sid, confirmation, key))
        await publish(c, 0)
        assert ok(await submit(c, sid, confirmation, key)) == result
        assert await counts(c, sid) == {
            "proposals": 1,
            "confirmations": 1,
            "submissions": 1,
            "approvals": 1,
        }


@pytest.mark.parametrize("ordinary", [False, True])
async def test_formal_threshold_equality_is_high_but_budget_cap_equality_is_allowed(
    investigation_api, ordinary
):
    c = investigation_api
    sid = await new(c, "procurement", WHO)
    await publish(c, 6000)
    with respx.mock(assert_all_called=False) as routes:
        _, quote = replay(c, routes, quote_price=6000)
        if ordinary:
            provider = routes.post(MODEL_URL).mock(
                return_value=completion(
                    proposal={
                        "schema_version": 2,
                        "ops": [
                            {**ADD, "recipients": ["emp"]},
                            {"op": "set_draft_meta", "purpose": "研发", "budget_cents": 6000},
                        ],
                    }
                )
            )
        else:
            provider = model_replay(routes, reuse=False)
        first = ok(
            await send_turn(
                c,
                sid,
                turn_body(
                    "帮 emp 起草 1 席 ci-seat，用于研发，预算 60 元" if ordinary else NEW_ONLY
                ),
            )
        )
        assert ("investigation" in first) is not ordinary
        assert provider.call_count == (1 if ordinary else 3)
        if ordinary:
            body = await prepared_body(c, sid, first["version"], reuse=False)
            proposal = ok(await post(c, f"/{sid}/proposals", body, WHO))
            confirmation = ok(await confirm(c, sid, proposal))
            ok(await submit(c, sid, confirmation, str(uuid4())))
        else:
            saved = await save_lines(
                c,
                sid,
                first["version"],
                [{"item_id": "ci-seat", "quantity": 1, "assignee_ids": ["emp"], "reuse": False}],
                exception_reason="研发项目需要采购",
            )
            version = saved["version"]
            rejected(
                await post(c, f"/{sid}/procurement-prepare", {"expected_version": version}, WHO),
                CONDITION_NOT_MET,
            )
            assert quote.call_count == 1
            assert not any((await counts(c, sid)).values())
            request = {
                "business_type": "procurement",
                "text": "采购助手明确方案",
                "purpose": "研发",
                "department_id": "front",
                "lines": [
                    {
                        "item_id": "ci-seat",
                        "quantity": 1,
                        "assignee_ids": ["emp"],
                        "quote": "supplier-opaque-quote",
                    }
                ],
                "expected_total_cents": 6000,
                "exception_reason": "研发项目需要采购",
            }
            rejected(
                await post(
                    c,
                    f"/{sid}/proposals",
                    {"proposal_key": str(uuid4()), "expected_version": version, "request": request},
                    WHO,
                ),
                CONDITION_NOT_MET,
            )
            assert not any((await counts(c, sid)).values())


async def test_unknown_and_cross_department_get_identical_sealed_denial(investigation_api):
    c = investigation_api
    responses = []
    for recipient in ("unknown", "back_emp"):
        sid = await new(c, "procurement", WHO)
        body = turn_body(TEXT.replace(" emp ", f" {recipient} "))
        with respx.mock(assert_all_called=False) as routes:
            replay(c, routes)
            provider = model_replay(routes, recipient=recipient)
            first = ok(await send_turn(c, sid, body))
            again = ok(await send_turn(c, sid, body))
            assert first.get("requirement_state") == {} and "investigation" not in first
            assert first.get("inquiry", {}).get("items")
            assert set(first["inquiry"]["items"][0]) >= {
                "chunk_id",
                "version",
                "citation",
                "quote",
                "char_start",
                "char_end",
            }
            assert first["inquiry"] == again["inquiry"]
            assert provider.call_count == 3
            assert recipient not in json.dumps(first)
            responses.append({k: v for k, v in first.items() if k != "turn_key"})
    assert responses[0] == responses[1]


@pytest.mark.parametrize("complete", [True, False])
async def test_emit_at_tool_limit_only_saves_a_verified_draft(investigation_api, complete):
    c = investigation_api
    sid = await new(c, "procurement", WHO)
    await publish(c, 6000)
    body = turn_body()
    batch = [call("read_catalog", "{}", "catalog")]
    if complete:
        batch.extend(
            [
                call("read_budget_threshold", "{}", "threshold"),
                call("read_authorized_people", '{"query":"emp"}', "person"),
                call("read_reusable_licenses", '{"item_id":"ci-seat"}', "stock"),
            ]
        )
    batch.extend(call("read_catalog", "{}", f"repeat-{i}") for i in range(6 - len(batch)))
    with respx.mock(assert_all_called=False) as routes:
        _, quote = replay(c, routes)
        provider = routes.post(MODEL_URL).mock(
            side_effect=[
                completion(calls=batch),
                completion(
                    proposal={
                        "schema_version": 2,
                        "ops": [
                            {**ADD, "recipients": ["emp"], "reuse_mode": "preferred"},
                            {"op": "set_draft_meta", "purpose": "研发"},
                        ],
                    }
                )
                if complete
                else completion(),
            ]
        )
        turn = ok(await send_turn(c, sid, body))
        assert provider.call_count == 2 and not quote.called
        assert "tools" not in json.loads(provider.calls[-1].request.content)
    projection = turn["investigation"]
    assert projection["budget_exhausted"] and projection["budget_reason"] == "tool_calls"
    state = turn["requirement_state"]
    reply = turn["procurement_reply"]
    if complete:
        assert [(line["item_id"], line["quantity"]) for line in state["lines"]] == [("ci-seat", 1)]
        assert {p["kind"] for p in state["investigation_preconditions"]} == {
            "min_available",
            "below_approval_threshold",
        }
        assert "已核实起草条件" in reply and "未起草" not in reply
    else:
        assert not state and "证据不足，未起草采购" in reply
    view = ok(await c["client"].get(BASE + f"/{sid}", headers=auth(WHO)))
    assert view["requirement_state"] == state


async def seed_second(c):
    async with c["service"].connection() as conn:
        await conn.execute(
            "UPDATE mockcorp_state SET state=jsonb_set(state, '{orders,front-2}', "
            "state->'orders'->'front-1' || jsonb_build_object('id','front-2','item',%s::text)) "
            "WHERE tenant=%s",
            (SECOND_SKU, c["tenant"]),
        )
        await conn.execute(
            "INSERT INTO mockcorp_asset_metadata "
            "(tenant,system,resource_type,resource_id,department_id,data,version) "
            "SELECT tenant,system,resource_type,'front-2',department_id,data,version "
            "FROM mockcorp_asset_metadata WHERE tenant=%s AND resource_id='front-1'",
            (c["tenant"],),
        )


def reused_line(item, *people):
    return {"item_id": item, "quantity": len(people), "assignee_ids": list(people), "reuse": True}


async def save_lines(c, sid, version, lines, *, exception_reason=None):
    body = turn_body("保存采购草稿", version)
    draft = {"purpose": "研发", "lines": lines}
    if exception_reason is not None:
        draft["exception_reason"] = exception_reason
    body["facts"] = {"procurement_draft": json.dumps(draft)}
    return ok(await send_turn(c, sid, body))


@pytest.mark.parametrize("drift", ["stock", "threshold"])
async def test_second_investigation_retains_first_line_conditions(investigation_api, drift):
    c = investigation_api
    sid = await new(c, "procurement", WHO)
    await seed_second(c)
    await publish(c, 6000)
    with respx.mock(assert_all_called=False) as routes:
        _, quote = replay(c, routes, with_second=True)
        model_replay(routes)
        first = ok(await send_turn(c, sid, turn_body()))
        original = first["requirement_state"]["investigation_preconditions"]
        if drift == "threshold":
            await publish(c, 6000)
        model_replay(routes, item=SECOND_SKU, recipient="peer")
        second = ok(await send_turn(c, sid, turn_body(SECOND_TEXT, first["version"])))
        state = second["requirement_state"]
        assert {line["item_id"] for line in state["lines"]} == {"ci-seat", SECOND_SKU}
        merged = state["investigation_preconditions"]
        assert all(condition in merged for condition in original)
        assert {p["item_id"] for p in merged if p["kind"] == "min_available"} == {
            "ci-seat",
            SECOND_SKU,
        }
        threshold_baselines = [
            p["policy_version"] for p in merged if p["kind"] == "below_approval_threshold"
        ]
        assert (
            len(set(threshold_baselines))
            == len(threshold_baselines)
            == (2 if drift == "threshold" else 1)
        )
        assert not state.get("investigation_required")
        saved = await save_lines(
            c,
            sid,
            second["version"],
            [
                reused_line("ci-seat", "emp"),
                reused_line(SECOND_SKU, "peer"),
            ],
        )
        version = saved["version"]
        prepared = await post(c, f"/{sid}/procurement-prepare", {"expected_version": version}, WHO)
        if drift == "threshold":
            rejected(prepared, OBS_CHANGED)
            assert not quote.called
            assert not any((await counts(c, sid)).values())
            request = {
                "business_type": "procurement",
                "text": "采购助手明确方案",
                "purpose": "研发",
                "department_id": "front",
                "lines": [
                    {
                        "item_id": sku,
                        "quantity": 1,
                        "assignee_ids": [person],
                        "reuse_allocations": [{"order_id": order_id, "assignee_ids": [person]}],
                    }
                    for sku, person, order_id in (
                        ("ci-seat", "emp", "front-1"),
                        (SECOND_SKU, "peer", "front-2"),
                    )
                ],
                "expected_total_cents": 0,
            }
        else:
            ready = ok(prepared)
            assert ready["status"] == "ready", ready
            request = ready["request"]
            await stock(c, 1)
        result = await post(
            c,
            f"/{sid}/proposals",
            {"proposal_key": str(uuid4()), "expected_version": version, "request": request},
            WHO,
        )
        rejected(result, OBS_CHANGED if drift == "threshold" else CONDITION_NOT_MET)
        if drift == "threshold":
            assert not quote.called
        assert not any((await counts(c, sid)).values())


@pytest.mark.parametrize("replace", [False, True])
async def test_other_line_cannot_clear_required_recheck_and_withdrawal_clears_it(
    investigation_api,
    replace,
):
    c = investigation_api
    sid = await new(c, "procurement", WHO)
    await seed_second(c)
    await publish(c, 6000)
    with respx.mock(assert_all_called=False) as routes:
        replay(c, routes, with_second=True)
        model_replay(routes)
        first = ok(await send_turn(c, sid, turn_body()))
        line_id = first["requirement_state"]["lines"][0]["line_id"]
        edit = {"op": "update_line", "target_line_id": line_id}
        if replace:
            edit["new_item_id"] = SECOND_SKU
            edit_text = "把 ci-seat 换成 editor-seat"
        else:
            edit["quantity"] = 2
            edit_text = "把 ci-seat 的席位数改为 2 席"
        routes.post(MODEL_URL).mock(
            return_value=completion(proposal={"schema_version": 2, "ops": [edit]})
        )
        changed = ok(await send_turn(c, sid, turn_body(edit_text, first["version"])))
        assert changed["requirement_state"]["investigation_required"] is True
        assert changed["requirement_state"]["ask"]["type"] == "condition"

        async def assert_blocked(version):
            result = await post(
                c,
                f"/{sid}/proposals",
                {
                    "proposal_key": str(uuid4()),
                    "expected_version": version,
                    "request": {},
                },
                WHO,
            )
            rejected(result, OBS_CHANGED)

        await assert_blocked(changed["version"])
        sku, person, text = (
            ("ci-seat", "emp", TEXT) if replace else (SECOND_SKU, "peer", SECOND_TEXT)
        )
        provider = model_replay(routes, item=sku, recipient=person)
        other = ok(await send_turn(c, sid, turn_body(text, changed["version"])))
        assert "tools" not in json.loads(provider.calls[-1].request.content)
        state = other["requirement_state"]
        assert {line["item_id"] for line in state["lines"]} == {"ci-seat", SECOND_SKU}, (
            other.get("procurement_reply"),
            other.get("investigation", {}).get("condition_trace"),
        )
        assert state["investigation_required"] is True
        assert state["ask"]["type"] == "condition"
        assert other["procurement_reply"] == state["ask"]["question"]
        await assert_blocked(other["version"])
        withdrawn = ok(await send_turn(c, sid, turn_body("撤回采购", other["version"])))
        state = withdrawn["requirement_state"]
        assert state["intent"] == "withdrawn"
        assert not any(key.startswith("investigation_") for key in state)
        assert not any((await counts(c, sid)).values())
