"""First-person references resolve only to the authorized speaker."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from apps.api import assistant, procurement
from core.assistant import procurement_interpreter
from core.assistant.contracts import ProcurementIntake
from core.assistant.procurement_conversation import (
    plan_proposal,
    prepare_proposal_recipients,
    project_proposal,
    proposal_ask,
)
from core.assistant.procurement_dialogue import apply_procurement_turn, revocation_kind
from core.assistant.procurement_interpreter import (
    AddLineOp,
    ConversationalOp,
    IntakeCache,
    RemoveLineOp,
    SetDraftMetaOp,
    TurnProposal,
)

CATALOG = [{"item_id": "ci-seat", "name": "持续集成席位"}]


@pytest.mark.parametrize("department, expected", [("front", ["emp"]), ("back", [])])
@pytest.mark.parametrize("recipient", ["我自己", "我本人", "本人"])
def test_self_reference_cannot_be_captured_by_a_directory_display_name(
    department, expected, recipient
):
    directory = {
        "department_id": "front",
        "items": [
            {"id": "emp", "department_id": department},
            {"id": "peer", "display_name": recipient, "department_id": "front"},
        ],
    }
    state = apply_procurement_turn(
        f"给{recipient}留一席持续集成席位，用来跑构建。",
        {},
        catalog=CATALOG,
        directory=directory,
        subject_id="emp",
        started=True,
    )
    assert state["lines"][0]["assignee_ids"] == expected
    assert (state.get("pending_question") == "assignees_unmatched") is (not expected)


def test_use_for_edit_keeps_item_quantity_assignees_and_explicit_budget():
    directory = {"department_id": "front", "items": [{"id": "emp", "department_id": "front"}]}

    def edit(text, previous):
        return apply_procurement_turn(
            text, previous, catalog=CATALOG, directory=directory, subject_id="emp", started=True
        )

    before = edit("帮我采购 1 席持续集成席位给我用，用于构建，预算 100 元。", {})
    assert before["budget_cents"] == 10000 and before["purpose"] == "构建"
    updated = edit("就用来跑预发布构建，55 块这个价我记下了。先别提交。", before)
    assert updated == {**before, "purpose": "跑预发布构建"}
    assert edit("先别送审批。", updated) == updated
    assert revocation_kind("不用继续办。") == "purchase"


@pytest.mark.parametrize(
    ("text", "recipients", "actor_department", "people"),
    [
        ("为本人买一席 ci-seat", ["本人"], "front", ["emp"]),
        ("给自己买一席 ci-seat", ["自己"], "front", ["emp"]),
        ("我自己买一席 ci-seat，最多 300.00 元。", ["我自己"], "front", ["emp"]),
        ("我自己买一席 ci-seat，最多 300.00 元。", None, "front", ["emp"]),
        ("买一席 ci-seat，给自己用。", None, "front", ["emp"]),
        ("给我自己和 peer 买两席 ci-seat。", ["我自己", "peer"], "front", ["emp", "peer"]),
        ("给我自己和 peer 买两席 ci-seat。", ["peer"], "front", ["peer"]),
        ("给我自己和 peer 买两席 ci-seat。", None, "front", []),
        ("给我自己和 back_emp 买两席 ci-seat。", ["我自己", "back_emp"], "front", None),
        ("给自己买一席 ci-seat", None, "back", None),
        ("我想买一席 ci-seat", ["我"], "front", []),
        ("我想给 peer 买一席 ci-seat", ["我", "peer"], "front", ["peer"]),
        ("给自己买一席 ci-seat", ["peer"], "front", ["peer"]),
        ("买一席 ci-seat，peer 自己用", ["自己"], "front", []),
        ("买一席 ci-seat，用途是本人使用培训", ["本人"], "front", []),
        ("给自己买一席 ci-seat，备注 back_emp", ["自己", "back_emp"], "front", None),
        ("给自己买一席 ci-seat，备注外部张三", ["我自己", "外部张三"], "front", None),
        ("给自己和外部张三买两席 ci-seat", None, "front", None),
    ],
)
async def test_proposal_binds_self_only_to_the_visible_speaker(
    monkeypatch, text, recipients, actor_department, people
):
    async def directory(*_):
        return {
            "department_id": "front",
            "items": [
                {"id": "emp", "department_id": actor_department},
                {"id": "peer", "display_name": "自己", "department_id": "front"},
                {"id": "back_emp", "department_id": "back"},
            ],
        }

    monkeypatch.setattr(procurement, "people", directory)
    proposal = TurnProposal(
        schema_version=2,
        ops=[
            AddLineOp(
                op="add_line",
                item_id="ci-seat",
                quantity=2 if "两席" in text else 1,
                recipients=recipients,
            )
        ],
    )
    _, mapping, plan = await prepare_proposal_recipients(
        plan_proposal(proposal, {}),
        {},
        [text, "上一轮为本人买一席 ci-seat"],
        SimpleNamespace(id="emp"),
        None,
        utterance=text,
    )
    if people is None:
        assert mapping is None
    else:
        state = project_proposal({}, plan.ordered_write_ops, CATALOG, mapping)
        assert state["lines"][0]["assignee_ids"] == people
        ask = "purpose" if len(people) == proposal.ops[0].quantity else "assignees"
        assert proposal_ask(state, CATALOG)["type"] == ask


@pytest.mark.parametrize("tokens", [["我自己"], None])
async def test_shared_purchase_keeps_only_already_present_self_recipients(monkeypatch, tokens):
    async def directory(*_):
        return {"department_id": "front", "items": [{"id": "emp", "department_id": "front"}]}

    monkeypatch.setattr(procurement, "people", directory)
    text = "给自己买一席 code-seat 和一席 observability-seat。"
    catalog = [{"item_id": item, "name": item} for item in ("code-seat", "observability-seat")]
    proposal = TurnProposal(
        schema_version=2,
        ops=[
            AddLineOp(op="add_line", item_id=row["item_id"], quantity=1, recipients=tokens)
            for row in catalog
        ],
    )
    _, mapping, plan = await prepare_proposal_recipients(
        plan_proposal(proposal, {}), {}, [text], SimpleNamespace(id="emp"), None, utterance=text
    )
    state = project_proposal({}, plan.ordered_write_ops, catalog, mapping)
    expected = ["emp"] if tokens else []
    assert [line["assignee_ids"] for line in state["lines"]] == [expected, expected]
    assert proposal_ask(state, catalog)["type"] == ("purpose" if tokens else "assignees")


@pytest.fixture
def intake_dependencies(monkeypatch):
    cache = IntakeCache()
    monkeypatch.setattr(procurement_interpreter, "INTAKE_CACHE", cache)
    subject = SimpleNamespace(id="emp", tenant="test")
    # Only read-side admission is exposed: any attempted durable write fails the test.
    service = SimpleNamespace(safe=Mock(), admit=AsyncMock(), approvals=Mock(spec_set=[]))

    async def admit_intake(sub, svc):
        return await svc.admit(sub, "procurement")

    monkeypatch.setattr(assistant, "_admit_procurement_intake", admit_intake)
    model = SimpleNamespace(readiness=Mock(return_value=None))
    return cache, subject, service, model


async def test_n03_first_person_self_use_in_unified_intake(monkeypatch, intake_dependencies):
    _, subject, service, model = intake_dependencies
    text = "我想采购一席 observability-seat 自用，预算上限为 300 元。"
    proposal = TurnProposal(
        schema_version=2,
        ops=[
            AddLineOp(op="add_line", item_id="observability-seat", quantity=1),
            SetDraftMetaOp(op="set_draft_meta", budget_cents=30_000),
        ],
    )
    interpret = AsyncMock(return_value=proposal)
    monkeypatch.setattr(procurement_interpreter.ProcurementInterpreter, "interpret", interpret)
    catalog = [{"item_id": "observability-seat", "name": "可观测性席位"}]
    monkeypatch.setattr(assistant, "_fetch_catalog", AsyncMock(return_value=catalog))
    monkeypatch.setattr(assistant, "get_settings_dep", Mock(return_value=None))
    directory = {"department_id": "front", "items": [{"id": "emp", "department_id": "front"}]}
    monkeypatch.setattr(procurement, "people", AsyncMock(return_value=directory))

    result = await assistant.procurement_intake(
        ProcurementIntake(content=text, unified=True), subject, service, None, model
    )

    interpret.assert_awaited_once()
    service.admit.assert_awaited_once_with(subject, "procurement")
    assert service.approvals.mock_calls == []
    assert result["status"] == "clarify"
    assert result["ask"]["type"] == "purpose"
    assert result["requirement"]["lines"][0]["assignee_ids"] == ["emp"]
    assert result["requirement"]["budget_cents"] == 30_000


@pytest.mark.parametrize(
    "text",
    [
        "本次采购就先取消吧",
        "本次采购我先取消吧",
        "取消掉本次采购",
        "这次采购先不要了",
        "本次采购不继续办理了",
    ],
)
async def test_n05_colloquial_whole_order_withdrawal_in_unified_intake(text, intake_dependencies):
    cache, subject, service, model = intake_dependencies
    key = uuid4()
    original = {"lines": [{"item_id": "ci-seat", "quantity": 1, "assignee_ids": ["emp"]}]}
    cache.put(
        subject.tenant, subject.id, key, interpretation=None, requirement=original, content="采购"
    )

    result = await assistant.procurement_intake(
        ProcurementIntake(content=text, unified=True, intake_key=key), subject, service, None, model
    )

    assert result["intent"] == "withdrawn"
    assert result["status"] == "not_handled"
    assert result["requirement"] == {}
    assert "intake_key" not in result
    model.readiness.assert_not_called()
    service.admit.assert_not_awaited()
    assert service.approvals.mock_calls == []
    assert cache.get(subject.tenant, subject.id, key).requirement == original


@pytest.fixture
async def clarify_line_intake(monkeypatch, intake_dependencies):
    cache, subject, service, model = intake_dependencies
    clock = Mock(return_value=0.0)
    monkeypatch.setattr(cache, "_clock", clock)
    history = "给 emp 一席 design-seat，给 intern 一席 ci-seat。"
    original = {
        "intent": "start",
        # Older cache entries need stable reducer IDs, not positions from the interpreter.
        "lines": [
            {"item_id": "design-seat", "quantity": 1, "assignee_ids": ["emp"]},
            {"item_id": "ci-seat", "quantity": 1, "assignee_ids": ["intern"]},
        ],
    }
    key = uuid4()
    catalog = [*CATALOG, {"item_id": "design-seat", "name": "设计席位"}]
    fetch = AsyncMock(return_value=catalog)
    clarify = TurnProposal(schema_version=2, ops=[ConversationalOp(op="clarify_needed")])
    interpret = AsyncMock(return_value=clarify)
    directory = {
        "department_id": "front",
        "items": [
            {"id": "emp", "department_id": "front"},
            {"id": "intern", "department_id": "front"},
            {"id": "back_emp", "department_id": "back"},
        ],
    }
    people = AsyncMock(return_value=directory)
    monkeypatch.setattr(assistant, "_fetch_catalog", fetch)
    monkeypatch.setattr(assistant, "get_settings_dep", Mock(return_value=None))
    monkeypatch.setattr(procurement, "people", people)
    monkeypatch.setattr(procurement_interpreter.ProcurementInterpreter, "interpret", interpret)

    def seed(content=history):
        cache.put(
            subject.tenant,
            subject.id,
            key,
            interpretation=None,
            requirement=original,
            content=content,
        )

    async def intake(text, *, unified=True, with_parent=True):
        return await assistant.procurement_intake(
            ProcurementIntake(
                content=text, unified=unified, intake_key=key if with_parent else None
            ),
            subject,
            service,
            None,
            model,
        )

    def entry(child=key):
        return cache.get(subject.tenant, subject.id, child)

    return SimpleNamespace(
        intake=intake,
        seed=seed,
        entry=entry,
        original=original,
        key=key,
        clock=clock,
        service=service,
        subject=subject,
        interpret=interpret,
        people=people,
        fetch=fetch,
        catalog=catalog,
    )


@pytest.mark.parametrize(
    "text",
    [
        "只删除已有的 ci-seat 行（使用人 intern），保留 design-seat 行。",
        "把已有的 ci-seat 那一行删掉，design-seat 行保留不变。",
        "将「ci-seat」行移除，保留设计席位（使用人为 emp）。",
        "只删除使用人为 intern 的 ci-seat 行，同时保留 design-seat 行。",
        "只删除已有的使用人为 intern 的 ci-seat 采购行，继续保留 design-seat 申请行。",
        "只删除给 intern 的 ci-seat 行，保留为 emp 的 design-seat 行。",
    ],
)
async def test_l03_recovers_only_the_single_removal_after_model_clarifies(
    clarify_line_intake, text
):
    c = clarify_line_intake
    c.seed()
    result = await c.intake(text)
    assert (result["status"], result["intent"], result["ask"]["type"]) == (
        "clarify",
        "start",
        "purpose",
    )
    assert result["intake_key"] != str(c.key)
    (line,) = result["requirement"]["lines"]
    assert (line["line_id"], line["item_id"], line["assignee_ids"], line["quantity"]) == (
        "L1",
        "design-seat",
        ["emp"],
        1,
    )
    assert c.entry().requirement == c.original
    child = c.entry(result["intake_key"])
    assert child.parent_key == str(c.key) and child.chain_id == c.entry().chain_id
    assert child.interpretation.ops == [
        RemoveLineOp(op="remove_line", target_line_id="L2", target_item_id="ci-seat")
    ]
    c.interpret.assert_awaited_once()
    c.service.admit.assert_awaited_once_with(c.subject, "procurement")
    c.people.assert_awaited_once()
    assert c.service.approvals.mock_calls == []


@pytest.mark.parametrize(
    "text",
    [
        "把 design-seat 的使用人改为 intern，再删除 ci-seat 行",
        "删除 ci-seat 的使用人 intern",
        "删除 ci-seat 行的使用人 intern",
        "把 intern 从 ci-seat 行删掉",
        "删掉给 intern 的使用人",
        "只删除使用人为 emp 的 ci-seat 行，同时保留 design-seat 行",
        "只删除使用人为 intern 的 ci-seat 行（intern），继续保留 design-seat 行",
        "不要删除给 intern 的 ci-seat 行，同时保留 design-seat 行",
        "只删除给 intern 的 ci-seat 行，继续保留给 intern 的 design-seat 行",
        "只删除给 intern 的 ci-seat 行，继续保留给 intern 的 ci-seat 行",
        "把 design-seat 的使用人改为 intern，同时删掉给 intern 的 ci-seat 行",
        "删除 ci-seat 行（使用人 emp）",
        "不要删除 ci-seat 行",
        "要删除 ci-seat 行吗？",
        "如果超预算，删除 ci-seat 行",
        "同事建议删除 ci-seat 行",
        "删除 ci-seat 行，保留 ci-seat 行",
        "删除 ci-seat 行，再买 observability-seat",
        "删除 ci-seat 行，查 design-seat 单价",
        "删除 ci-seat 行，补充用途为历史模块维护",
    ],
)
async def test_clarify_recovery_never_drops_another_clause(clarify_line_intake, text):
    c = clarify_line_intake
    c.seed()
    result = await c.intake(text)
    assert [line["item_id"] for line in result["requirement"]["lines"]] == [
        "design-seat",
        "ci-seat",
    ]
    assert c.entry().requirement == c.original
    assert c.service.approvals.mock_calls == []
    c.interpret.assert_awaited_once()


@pytest.mark.parametrize(
    ("text", "topic"),
    [
        ("把 ci-seat 改为两席又删除 ci-seat，软件采购审批门槛是多少？", "policy"),
        ("把 ci-seat 的使用人改为 emp，又删除 ci-seat；还有可复用席位吗？", "reusable_license"),
    ],
)
async def test_l04_n05_clarify_does_not_override_conflict_or_read(
    monkeypatch, clarify_line_intake, text, topic
):
    from apps.api import procurement_inquiries

    c = clarify_line_intake
    c.seed()
    read = AsyncMock(return_value={"topic": topic, "status": "empty"})
    monkeypatch.setattr(procurement_inquiries, "inquiry_result", read)
    result = await c.intake(text)
    assert (result["status"], result["action"], result["requirement"]) == ("clarify", "reply", {})
    assert result["inquiry"]["topic"] == topic
    assert read.await_args.args[0].topic == topic
    assert not result.get("intake_key") and c.entry().requirement == c.original
    assert c.service.approvals.mock_calls == []


@pytest.mark.parametrize("available", [0, 1])
async def test_single_line_recovery_still_checks_remaining_hard_stock(
    monkeypatch, clarify_line_intake, available
):
    from core.assistant import procurement_draft

    c = clarify_line_intake
    c.original["purpose"] = "历史模块维护"
    c.original["lines"][0].update(reuse_mode="required", shortfall_policy="block")
    c.seed()
    stock = AsyncMock(
        return_value=[
            {"department_id": "front", "item_id": "design-seat", "available": available},
            {"department_id": "back", "item_id": "design-seat", "available": 10},
        ]
    )
    monkeypatch.setattr(procurement_draft, "inventory", stock)

    result = await c.intake("删除 ci-seat 行，保留 design-seat 行不变。")
    stock.assert_awaited_once_with(c.service.approvals, c.subject)
    assert [line["item_id"] for line in result["requirement"]["lines"]] == ["design-seat"]
    if available:
        assert (result["status"], result["action"]) == ("ready", "start_procurement")
        assert result["intake_key"] != str(c.key)
    else:
        assert result["status"] == "condition_not_met"
        assert result["inventory"] == {"required": 1, "available": 0}
        assert not result.get("intake_key")
    assert c.entry().requirement == c.original
    assert c.service.approvals.mock_calls == []


@pytest.mark.parametrize(
    ("obstacle", "status"),
    [
        ("expired", "clarify"),
        ("sku_missing", "clarify"),
        ("catalog_down", "unavailable"),
        ("admission_403", "forbidden"),
        ("history_cross_department", "forbidden"),
        ("snapshot_cross_department", "forbidden"),
        ("non_unified", "clarify"),
        ("non_clarify_model", "not_handled"),
        ("no_parent", "clarify"),
    ],
)
async def test_single_line_recovery_retains_existing_intake_guards(
    clarify_line_intake, obstacle, status
):
    c = clarify_line_intake
    if obstacle == "snapshot_cross_department":
        c.original["lines"][1]["assignee_ids"] = ["back_emp"]
    if obstacle == "history_cross_department":
        c.seed("给 back_emp 买一席 ci-seat，给 emp 买一席 design-seat。")
    elif obstacle != "no_parent":
        c.seed()
    if obstacle == "expired":
        c.clock.return_value = 181
    elif obstacle == "sku_missing":
        c.fetch.return_value = [row for row in c.catalog if row["item_id"] != "ci-seat"]
    elif obstacle == "catalog_down":
        c.fetch.side_effect = TimeoutError()
    elif obstacle == "admission_403":
        c.service.admit.side_effect = assistant.ApprovalError(
            403, "assistant_business_scope_revoked"
        )
    elif obstacle == "non_clarify_model":
        c.interpret.return_value = TurnProposal(
            schema_version=2,
            ops=[ConversationalOp(op="chitchat"), ConversationalOp(op="clarify_needed")],
        )
    result = await c.intake(
        "只删除已有的 ci-seat 行，保留 design-seat 行。",
        unified=obstacle != "non_unified",
        with_parent=obstacle != "no_parent",
    )
    assert result["status"] == status
    if obstacle in {"expired", "sku_missing"}:
        assert result["ask"]["type"] == "restart"
    if obstacle in {"no_parent", "non_unified"}:
        c.service.admit.assert_not_awaited()
    else:
        assert not result.get("intake_key")
    if obstacle == "expired":
        c.interpret.assert_not_awaited()
    elif obstacle != "no_parent":
        assert c.entry().requirement == c.original
    if obstacle == "non_unified":
        assert result["requirement"] == c.original
    assert not result.get("inventory") and c.service.approvals.mock_calls == []


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "为 emp 办理一席 code-seat，明确只能使用现有的可复用席位，缺席位就停止办理，不再补买",
            None,
        ),
        ("只能使用现有的可复用席位，不再补买", None),
        ("现有的可复用席位不足就停止办理吧，同时不再补买", None),
        ("现有的可复用席位不足就停止办理吧，同时撤回补买授权", "topup"),
        ("只能使用现有可用席位，不再补买", None),
        ("只能使用现有的可用库存不再补买", None),
        ("如果现有可复用席位不够用就停止办理", None),
        ("没有现有的可复用席位就停止办理", None),
        ("若现有的可用库存不足，停止办理", None),
        ("只能使用现有的可复用席位，撤回补买授权", "topup"),
        ("只能使用现有的可复用席位。停止办理", "purchase"),
        ("不再补买", "topup"),
        ("我先撤回掉这笔申请", "purchase"),
        ("整单就放弃吧", "purchase"),
        ("不要了", None),
        ("不继续办理了", None),
        ("删掉 ci-seat 行", None),
        ("只取消掉本次采购的 ci-seat 行", None),
        ("给 emp 采购一席 ci-seat", None),
        ("同事说，本次采购先不要了", None),
        ("我听说，取消掉本次采购", None),
        ("不要取消掉本次采购", None),
        ("本次采购要不要了？", None),
        ("用途是‘本次采购先不要了’", None),
        ("本次采购先不要了的原因是什么", None),
    ],
)
def test_stock_shortfall_and_whole_purchase_withdrawal_do_not_overlap(text, expected):
    assert revocation_kind(text) == expected
