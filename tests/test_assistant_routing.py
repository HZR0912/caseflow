"""C3 frozen prototype cases and strict enum-only routing protocol."""

import pytest
from core.assistant.routing import Routing, rule_route
from pydantic import ValidationError

CASES = [
    ("我现在需要采购一些电脑", {"kind": "business", "business": "procurement"}),
    ("我需要采购两份MockCorp CI", {"kind": "business", "business": "procurement"}),
    (
        "为我准备一套持续集成工具，用于研发构建，给出采购建议",
        {"kind": "business", "business": "procurement"},
    ),
    ("帮我看看有没有空闲的设计许可", {"kind": "business", "business": "procurement"}),
    ("给新来的同事开账号和邮箱", {"kind": "business", "business": "onboarding"}),
    ("下个月有两个实习生来", {"kind": "business", "business": "onboarding"}),
    ("张三下周五最后一天，帮忙回收权限", {"kind": "business", "business": "offboarding"}),
    ("办理离职交接", {"kind": "business", "business": "offboarding"}),
    ("给王五开两周的生产库只读权限", {"kind": "business", "business": "role_change"}),
    ("把赵六的仓库权限收回来", {"kind": "business", "business": "role_change"}),
    ("给新同事办入职，顺便采购一个设计席位", {"kind": "business", "business": "onboarding"}),
    ("先转岗再申请临时权限", {"kind": "business", "business": "role_change"}),
    (
        "张三离职，同时给李四办入职",
        {"kind": "ambiguous", "candidates": ["offboarding", "onboarding"]},
    ),
    ("差旅报销标准是多少", {"kind": "policy"}),
    ("采购超过多少钱需要财务复核", {"kind": "policy"}),
    ("帮我退款", {"kind": "elsewhere", "target": "refund"}),
    ("把刚才那个申请取消", {"kind": "elsewhere", "target": "cancel"}),
    ("你好", {"kind": "unknown"}),
    ("你能做什么", {"kind": "unknown"}),
    ("今天天气怎么样", {"kind": "unknown"}),
    ("目录里有电脑吗", {"kind": "unknown"}),
    ("我的申请到哪一步了", {"kind": "unknown"}),
    ("持续集成工具", {"kind": "unknown"}),
    ("张三的事处理一下", {"kind": "unknown"}),
    ("为同事准备研发工具", {"kind": "unknown"}),
    ("李四调到后端组", {"kind": "unknown"}),
    ("张三不干了", {"kind": "unknown"}),
    ("想给团队配监控", {"kind": "unknown"}),
    ("王五要去别的部门了", {"kind": "unknown"}),
    ("帮小王办一下离岗手续", {"kind": "unknown"}),
    ("需要一个沙箱环境", {"kind": "unknown"}),
    ("我要报销", {"kind": "unknown"}),
]
D9 = [
    (
        "为我准备一席持续集成工具，用于研发构建。请查证后提出采购建议。",
        "procurement",
        {"kind": "business", "business": "procurement"},
    ),
    (
        "研发构建需要一席持续集成工具，看看现有许可能否利用。",
        "procurement",
        {"kind": "business", "business": "procurement"},
    ),
    ("先准备一席持续集成工具，用于研发构建。", "procurement", {"kind": "unknown"}),
    (
        "为我准备一席持续集成工具，用于研发构建，请核实能否办理。",
        "procurement",
        {"kind": "unknown"},
    ),
    (
        "请为 Trusted emp 办理入职账号、邮箱和岗位资源。",
        "onboarding",
        {"kind": "business", "business": "onboarding"},
    ),
    (
        "请为 Trusted emp 办理入职账号、邮箱和岗位资源，"
        "附带采购沙箱环境席位、持续集成席位，各一个，用途为入职开发环境。",
        "onboarding",
        {"kind": "business", "business": "onboarding"},
    ),
    (
        "请为同名同事办理入职账号和岗位资源。",
        "onboarding",
        {"kind": "business", "business": "onboarding"},
    ),
    (
        "请为新同事办理入职账号、邮箱和岗位资源。",
        "onboarding",
        {"kind": "business", "business": "onboarding"},
    ),
    (
        "请为 Trusted emp 现在办理离职，安排资源交接与账号回收。",
        "offboarding",
        {"kind": "business", "business": "offboarding"},
    ),
    (
        "请为 Trusted emp 现在办理离职，安排资源交接与账号回收。",
        "offboarding",
        {"kind": "business", "business": "offboarding"},
    ),
    ("请为同名同事现在办理离职。", "offboarding", {"kind": "business", "business": "offboarding"}),
    (
        "请为后端的 Trusted back_emp 现在办理离职。",
        "offboarding",
        {"kind": "business", "business": "offboarding"},
    ),
    (
        "请为 Trusted emp 现在转岗到 destination_engineer，"
        "安排原项目未结工单的接收，并说明保留、撤销及新增权限。",
        "role_change",
        {"kind": "business", "business": "role_change"},
    ),
    (
        "请为 Trusted emp 现在申请临时授权 destination_engineer，4分钟后到期，保留原权限。",
        "role_change",
        {"kind": "business", "business": "role_change"},
    ),
    (
        "请为 Trusted emp 现在申请临时授权 destination_engineer，10分钟后到期，保留原权限。",
        "role_change",
        {"kind": "business", "business": "role_change"},
    ),
    (
        "请为 Trusted emp 现在申请临时授权 destination_engineer，10分钟后到期，保留原权限。",
        "role_change",
        {"kind": "business", "business": "role_change"},
    ),
]


@pytest.mark.parametrize("text,expected", CASES)
def test_prototype_cases(text, expected):
    assert rule_route(text) == expected


@pytest.mark.parametrize("text,business,expected", D9)
def test_frozen_d9_cases_never_route_to_wrong_business(text, business, expected):
    value = rule_route(text)
    assert value == expected
    if value["kind"] == "business":
        assert value["business"] == business


@pytest.mark.parametrize(
    "patch",
    [
        {"schema_version": 2},
        {"kind": "other"},
        {"business": "refund"},
        {"business": None},
        {"second": "procurement"},
        {"kind": "unknown"},
        {"kind": "policy", "business": None, "second": "onboarding"},
        {"message": "free text"},
        {"schema_version": "1"},
    ],
)
def test_invalid_routing_is_rejected(patch):
    with pytest.raises(ValidationError):
        Routing.model_validate(
            {
                "schema_version": 1,
                "kind": "business",
                "business": "procurement",
                "second": None,
                **patch,
            }
        )


@pytest.mark.parametrize("kind", ["policy", "unknown", "unsupported"])
def test_nonbusiness_routing_has_no_business(kind):
    assert (
        Routing.model_validate(
            {"schema_version": 1, "kind": kind, "business": None, "second": None}
        ).kind
        == kind
    )


def test_two_distinct_businesses_are_allowed():
    assert (
        Routing.model_validate(
            {
                "schema_version": 1,
                "kind": "business",
                "business": "procurement",
                "second": "offboarding",
            }
        ).second
        == "offboarding"
    )
