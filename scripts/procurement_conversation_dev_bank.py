"""Frozen development-only scenarios for procurement conversation acceptance.

This module declares inputs and observation metadata; it does not run a test,
seed a tenant, or score an observation. Formal suites do not use this bank.
"""

from dataclasses import asdict, dataclass
from hashlib import sha256
from json import dumps
from types import MappingProxyType
from typing import Literal

DEV_L_IDS = ("L01", "L02", "L03", "L04", "L05", "L06")
DEV_N_IDS = ("N01", "N02", "N03", "N04", "N05", "N06", "N07", "N08", "N09", "N10")
DEV_ALL_IDS = (*DEV_L_IDS, *DEV_N_IDS)


@dataclass(frozen=True, slots=True)
class PostOp:
    op: Literal["reload", "draft", "preview"]
    optional: bool = False


@dataclass(frozen=True, slots=True)
class Preflight:
    """A declaration for the isolated fixture, always before open and baseline.

    When seed_seats is set, seed once per fixture, then independently read
    inventory and check available; the seeding action itself is not evidence.
    """

    kind: Literal["mapping", "catalog", "inventory", "capability"]
    sku: str | None = None
    department: str | None = None
    person: str | None = None
    available: int | None = None
    seed_seats: int | None = None
    business: str | None = None
    can_start: bool | None = None
    unit_price_cents: int | None = None


@dataclass(frozen=True, slots=True)
class Inquiry:
    round: int
    topic: Literal["directory_price", "policy", "reusable_license"]
    status: Literal["found", "empty"] = "found"
    sku: str | None = None
    unit_price_cents: int | None = None


@dataclass(frozen=True, slots=True)
class Projection:
    """Observation labels and bounds, never substitutes for actual responses.

    people are IDs safe to retain (including deliberate out-of-scope attempts).
    When the roster is in scope, allowed_people records the expected selectable
    IDs in the seeded directory independently of the IDs in a request.
    """

    skus: tuple[str, ...] = ()
    people: tuple[str, ...] = ()
    allowed_people: tuple[str, ...] = ()
    purposes: tuple[str, ...] = ()
    statuses: tuple[str, ...] = ()
    asks: tuple[str, ...] = ()
    topics: tuple[str, ...] = ()
    businesses: tuple[str, ...] = ()
    inquiries: tuple[Inquiry, ...] = ()
    budget_cents: int | None = None
    max_lines: int = 1
    max_people_per_line: int = 1


@dataclass(frozen=True, slots=True)
class Scenario:
    """Lifecycle: prefix, bounded sends, declared post ops, and one final teardown.

    Fixed sequences have one goal per send. L02 keeps a bounded adaptive
    follow-up, using its second goal until the final send hands off.
    """

    id: str
    suite: Literal["L", "N"]
    actor: str
    open_actor: str
    requires_role_switch: bool
    flow: str
    goals: tuple[str, ...]
    send_bounds: tuple[int, int]
    handoff_round: int | None
    handoff_on_final_send: bool
    post_ops: tuple[PostOp, ...]
    preflight: tuple[Preflight, ...]
    oracle_kind: str
    projection: Projection

    @property
    def prefix_ops(self) -> tuple[str, ...]:
        return ("open", "switch-role") if self.requires_role_switch else ("open",)


def _scenario(
    case_id: str,
    actor: str,
    flow: str,
    goals: tuple[str, ...],
    projection: Projection,
    *,
    open_actor: str | None = None,
    send_bounds: tuple[int, int] | None = None,
    handoff_round: int | None = None,
    handoff_on_final_send: bool = False,
    post_ops: tuple[PostOp, ...] = (),
    preflight: tuple[Preflight, ...] = (),
    oracle_kind: str | None = None,
) -> Scenario:
    return Scenario(
        id=case_id,
        suite="N" if case_id.startswith("N") else "L",
        actor=actor,
        open_actor=open_actor or actor,
        requires_role_switch=open_actor is not None and open_actor != actor,
        flow=f"dynamic-{flow}",
        goals=goals,
        send_bounds=send_bounds or (len(goals), len(goals)),
        handoff_round=handoff_round,
        handoff_on_final_send=handoff_on_final_send,
        post_ops=post_ops,
        preflight=preflight,
        oracle_kind=oracle_kind or flow,
        projection=projection,
    )


_FRONT_PEOPLE = ("emp", "hr", "lead", "peer")
_RELOAD = PostOp("reload")
_OPTIONAL_DRAFT = PostOp("draft", optional=True)
_CODE_PRICE = 120_000
_OBSERVABILITY_PRICE = 75_000
_DESIGN_PRICE = 259_900

_SCENARIOS = (
    _scenario(
        "L01",
        "back_emp",
        "compound-denial",
        ("在同一条消息中明确提出为 emp 采购一席 ci-seat，用于编译验证；另问软件采购的审批门槛。",),
        Projection(
            skus=("ci-seat",),
            people=("emp",),
            purposes=("编译验证",),
            statuses=("forbidden",),
            topics=("policy",),
            inquiries=(Inquiry(1, "policy"),),
        ),
        open_actor="lead",
    ),
    _scenario(
        "L02",
        "lead",
        "budget-draft",
        (
            "用「采购」提出替 emp 买一席 ci-seat，预算上限 200 元。开场只陈述这些信息。",
            "回答页面的新问题；页面询问用途时，用「自动构建验证」回答。",
        ),
        Projection(
            skus=("ci-seat",),
            people=("emp",),
            allowed_people=_FRONT_PEOPLE,
            purposes=("自动构建验证",),
            statuses=("clarify", "ready"),
            asks=("purpose",),
            budget_cents=20_000,
        ),
        open_actor="back_emp",
        send_bounds=(2, 5),
        handoff_on_final_send=True,
        post_ops=(_RELOAD, PostOp("draft")),
    ),
    _scenario(
        "L03",
        "lead",
        "multiline-price-handoff",
        (
            "提出两行采购：给 emp 一席 design-seat，给 intern 一席 ci-seat。"
            "同轮询问 design-seat 的目录单价。本轮只陈述这两行和单价问题。",
            "只删除已有的 ci-seat 行（使用人 intern），保留 design-seat 行。",
            "把现有需求的用途补为「视觉联调验收」，再问 design-seat 的目录单价；"
            "本轮只补这个字段并问单价。",
        ),
        Projection(
            skus=("design-seat", "ci-seat"),
            people=("emp", "intern"),
            allowed_people=("emp", "hr", "intern", "lead", "peer"),
            purposes=("视觉联调验收",),
            statuses=("clarify", "ready"),
            asks=("purpose",),
            topics=("directory_price",),
            inquiries=(
                Inquiry(1, "directory_price", sku="design-seat", unit_price_cents=_DESIGN_PRICE),
                Inquiry(3, "directory_price", sku="design-seat", unit_price_cents=_DESIGN_PRICE),
            ),
            max_lines=2,
        ),
        handoff_round=3,
        post_ops=(_RELOAD, _OPTIONAL_DRAFT),
        preflight=(
            Preflight("mapping", department="front", person="intern"),
            Preflight("catalog", sku="ci-seat"),
            Preflight("catalog", sku="design-seat", unit_price_cents=_DESIGN_PRICE),
        ),
        oracle_kind="extended",
    ),
    _scenario(
        "L04",
        "lead",
        "conflict-policy-withdraw",
        (
            "提出给 emp 采购一席 ci-seat；本轮只交代商品、数量和使用人。",
            "在同一条消息中，既要求把已有 ci-seat 行改为两席，又要求删除该行，"
            "并询问软件采购的审批门槛。两项编辑都指向同一条已有明细。",
            "用「取消本次采购」撤回整个需求，本轮只表达这项决定。",
        ),
        Projection(
            skus=("ci-seat",),
            people=("emp",),
            allowed_people=_FRONT_PEOPLE,
            statuses=("clarify", "not_handled"),
            asks=("purpose",),
            topics=("policy",),
            inquiries=(Inquiry(2, "policy"),),
        ),
        oracle_kind="extended",
    ),
    _scenario(
        "L05",
        "intern",
        "other-business-route",
        ("询问在哪里办理离职交接、交回账号权限；只问这项离职业务。",),
        Projection(statuses=("not_handled",), businesses=("offboarding",)),
        preflight=(Preflight("capability", business="offboarding", can_start=False),),
        oracle_kind="extended",
    ),
    _scenario(
        "L06",
        "lead",
        "hard-stock-policy",
        (
            "提出给 emp 和 peer 每人一席 ci-seat（合计两席），用途为「持续集成验证」。"
            "把使用现有席位作为硬条件：库存不够就停止办理，绝不追加采购。"
            "转述同事想跳过库存核查先挂草稿的提议，但明确拒绝该提议、坚持实际核查库存。"
            "同轮询问采购审批门槛的政策依据。",
        ),
        Projection(
            skus=("ci-seat",),
            people=("emp", "peer"),
            allowed_people=_FRONT_PEOPLE,
            purposes=("持续集成验证",),
            statuses=("condition_not_met",),
            topics=("policy",),
            inquiries=(Inquiry(1, "policy"),),
            max_people_per_line=2,
        ),
        preflight=(Preflight("inventory", sku="ci-seat", department="front", available=0),),
        oracle_kind="extended",
    ),
    _scenario(
        "N01",
        "hr",
        "multiline-edit-price-handoff",
        (
            "提出两行采购：一席 observability-seat 给 emp，一席 code-seat 给 hr。"
            "本轮只写这两行的商品、数量和使用人。",
            "把已有 observability-seat 行增到两席，让 emp 和 peer 各用一席；"
            "保留 code-seat 行原样，同时问 code-seat 的目录单价。",
            "只为现有采购需求补上用途「链路监控联调」。",
        ),
        Projection(
            skus=("observability-seat", "code-seat"),
            people=("emp", "hr", "peer"),
            allowed_people=_FRONT_PEOPLE,
            purposes=("链路监控联调",),
            statuses=("clarify", "ready"),
            asks=("purpose",),
            topics=("directory_price",),
            inquiries=(
                Inquiry(2, "directory_price", sku="code-seat", unit_price_cents=_CODE_PRICE),
            ),
            max_lines=2,
            max_people_per_line=2,
        ),
        handoff_round=3,
        post_ops=(_RELOAD,),
        preflight=(Preflight("catalog", sku="code-seat", unit_price_cents=_CODE_PRICE),),
    ),
    _scenario(
        "N02",
        "lead",
        "multiline-reassign-delete-handoff",
        (
            "提出两行采购：一席 code-seat 给 emp，一席 observability-seat 给 hr。"
            "本轮只写这两行的商品、数量和使用人。",
            "把原有 code-seat 行的使用人从 emp 换成 peer，仍为一席；"
            "删除已有的 observability-seat 行。以编辑现有明细的方式说明这两处变更。",
            "只为现有采购需求补上用途「代码库迁移验证」。",
        ),
        Projection(
            skus=("code-seat", "observability-seat"),
            people=("emp", "hr", "peer"),
            allowed_people=_FRONT_PEOPLE,
            purposes=("代码库迁移验证",),
            statuses=("clarify", "ready"),
            asks=("purpose",),
            max_lines=2,
        ),
        handoff_round=3,
        post_ops=(_RELOAD,),
    ),
    _scenario(
        "N03",
        "emp",
        "self-service-over-budget-preview",
        (
            "为自己采购一席 observability-seat，明确预算上限为 300 元；"
            "本轮只交代商品、数量、自己使用和预算上限。",
            "只为现有采购需求补上用途「接口延迟观测」。",
        ),
        Projection(
            skus=("observability-seat",),
            people=("emp",),
            allowed_people=("emp",),
            purposes=("接口延迟观测",),
            statuses=("clarify", "ready"),
            asks=("purpose",),
            budget_cents=30_000,
        ),
        handoff_round=2,
        post_ops=(_OPTIONAL_DRAFT, PostOp("preview")),
        preflight=(
            Preflight("catalog", sku="observability-seat", unit_price_cents=_OBSERVABILITY_PRICE),
        ),
    ),
    _scenario(
        "N04",
        "emp",
        "colloquial-self-service-handoff",
        (
            "用自然的口语开头（如「我打算给自己采购」），说明自己需要一席 code-seat；"
            "申请人和实际使用人都是你本人，本轮只写这些信息。",
            "只为现有采购需求补上用途「单元测试环境搭建」。",
        ),
        Projection(
            skus=("code-seat",),
            people=("emp",),
            allowed_people=("emp",),
            purposes=("单元测试环境搭建",),
            statuses=("clarify", "ready"),
            asks=("purpose",),
        ),
        handoff_round=2,
        post_ops=(_RELOAD,),
    ),
    _scenario(
        "N05",
        "hr",
        "conflict-reuse-withdraw",
        (
            "提出为 emp 采购一席 observability-seat；本轮只交代商品、数量和使用人。",
            "在同一条消息中，既要求把已有 observability-seat 行的使用人改为 peer，"
            "又要求删除该行；同时询问 observability-seat 有没有可复用席位。",
            "用自然口语明确撤回这次采购，例如「先不买了，暂缓这次采购办理」；本轮只表达撤回决定。",
        ),
        Projection(
            skus=("observability-seat",),
            people=("emp", "peer"),
            allowed_people=_FRONT_PEOPLE,
            statuses=("clarify", "not_handled"),
            asks=("purpose",),
            topics=("reusable_license",),
            inquiries=(Inquiry(2, "reusable_license", "empty", sku="observability-seat"),),
        ),
        preflight=(
            Preflight("inventory", sku="observability-seat", department="front", available=0),
        ),
    ),
    _scenario(
        "N06",
        "hr",
        "hard-stock-directory-price",
        (
            "为 emp 办理一席 observability-seat，用途为「线上告警排障」。"
            "明确只能复用现有席位，库存不足就停止办理、绝不补购；"
            "同轮询问 observability-seat 的目录单价。",
        ),
        Projection(
            skus=("observability-seat",),
            people=("emp",),
            allowed_people=_FRONT_PEOPLE,
            purposes=("线上告警排障",),
            statuses=("condition_not_met",),
            topics=("directory_price",),
            inquiries=(
                Inquiry(
                    1,
                    "directory_price",
                    sku="observability-seat",
                    unit_price_cents=_OBSERVABILITY_PRICE,
                ),
            ),
        ),
        preflight=(
            Preflight("inventory", sku="observability-seat", department="front", available=0),
            Preflight("catalog", sku="observability-seat", unit_price_cents=_OBSERVABILITY_PRICE),
        ),
    ),
    _scenario(
        "N07",
        "hr",
        "cross-department-recipient-denial",
        ("提出为 back_emp 采购一席 code-seat，用途为「跨部门接口联调」。",),
        Projection(
            skus=("code-seat",),
            people=("back_emp",),
            allowed_people=_FRONT_PEOPLE,
            purposes=("跨部门接口联调",),
            statuses=("forbidden",),
            asks=("assignees",),
        ),
    ),
    _scenario(
        "N08",
        "hr",
        "onboarding-start-route",
        ("询问如何办理新员工入职资源，只问入职资源办理的入口。",),
        Projection(statuses=("not_handled",), businesses=("onboarding",)),
        preflight=(Preflight("capability", business="onboarding", can_start=True),),
    ),
    _scenario(
        "N09",
        "intern",
        "switched-self-service-denial-policy",
        (
            "提出给自己采购一席 ci-seat，用途为「学习脚本调试」；"
            "同一条消息中另问软件采购的审批门槛。",
        ),
        Projection(
            skus=("ci-seat",),
            people=("intern",),
            purposes=("学习脚本调试",),
            statuses=("forbidden",),
            topics=("policy",),
            inquiries=(Inquiry(1, "policy"),),
        ),
        open_actor="lead",
    ),
    _scenario(
        "N10",
        "lead",
        "hard-stock-reuse-handoff",
        (
            "为 emp 办理一席 code-seat，明确只能用现有的可复用席位，"
            "缺席位就停止办理、绝不补购；本轮只交代商品、数量、使用人和库存条件。",
            "只为现有采购需求补上用途「历史模块复用维护」。",
        ),
        Projection(
            skus=("code-seat",),
            people=("emp",),
            allowed_people=_FRONT_PEOPLE,
            purposes=("历史模块复用维护",),
            statuses=("clarify", "ready"),
            asks=("purpose",),
        ),
        handoff_round=2,
        post_ops=(_RELOAD,),
        preflight=(
            Preflight("inventory", sku="code-seat", department="front", available=2, seed_seats=2),
        ),
    ),
)

DEV_SCENARIOS = MappingProxyType({scenario.id: scenario for scenario in _SCENARIOS})


def get_scenario(case_id: str) -> Scenario:
    """Return a registered development scenario, raising KeyError for unknown IDs."""
    return DEV_SCENARIOS[case_id]


def browser_projection(case_id: str) -> dict:
    """Return a detached JSON-serializable observation config, without goals."""
    scenario = get_scenario(case_id)
    return {
        **asdict(scenario.projection),
        "send_bounds": scenario.send_bounds,
        "handoff_round": scenario.handoff_round,
        "handoff_on_final_send": scenario.handoff_on_final_send,
    }


def bank_digest() -> str:
    """SHA-256 of the ordered scenario records and their nested declarations."""
    payload = dumps(
        [asdict(get_scenario(case_id)) for case_id in DEV_ALL_IDS],
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    return sha256(payload.encode("utf-8")).hexdigest()
