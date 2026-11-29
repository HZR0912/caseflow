import { mount } from "@vue/test-utils";
import { expect, it } from "vitest";
import PlanDag from "../src/PlanDag.vue";

const steps = [
  {
    id: "p1_user",
    operation: "identity.create_user",
    risk: "medium",
    reversibility: "compensable",
    saga_group: "p1_identity",
  },
  {
    id: "p1_mail",
    operation: "identity.create_mailbox",
    depends_on: ["p1_user"],
    risk: "medium",
    reversibility: "compensable",
    saga_group: "p1_identity",
  },
  {
    id: "p1_invite",
    operation: "code.invite_member",
    depends_on: ["p1_user", "p1_mail"],
    risk: "low",
    reversibility: "reversible",
    saga_group: "p1_access",
  },
  {
    id: "p1_ticket",
    operation: "ticket.create_ticket",
    depends_on: ["p1_user", "p1_invite"],
    risk: "low",
    reversibility: "irreversible",
    saga_group: "p1_access",
  },
];

it("lays steps out in dependency levels rather than a flat list", () => {
  const wrapper = mount(PlanDag, { props: { steps } });
  const levels = wrapper.findAll(".dag-levels > li");
  // p1_user → p1_mail → p1_invite → p1_ticket 是一条链，共 4 层
  expect(levels).toHaveLength(4);
  for (const level of levels)
    expect(level.findAll(".dag-node")).toHaveLength(1);
  expect(wrapper.text()).toContain("4 步 · 4 层");
});

it("puts independent steps on the same level", () => {
  const wrapper = mount(PlanDag, {
    props: {
      steps: [
        { id: "a", operation: "identity.create_user", risk: "medium" },
        { id: "b", operation: "identity.create_user", risk: "medium" },
        {
          id: "c",
          operation: "code.invite_member",
          depends_on: ["a", "b"],
          risk: "low",
        },
      ],
    },
  });
  const levels = wrapper.findAll(".dag-levels > li");
  expect(levels).toHaveLength(2);
  expect(levels[0].findAll(".dag-node")).toHaveLength(2);
  expect(levels[1].findAll(".dag-node")).toHaveLength(1);
});

it("uses actual dependencies even when the server array is not sorted", () => {
  const wrapper = mount(PlanDag, { props: { steps: [...steps].reverse() } });
  const levels = wrapper.findAll(".dag-levels > li");
  expect(levels).toHaveLength(4);
  expect(levels[0].text()).toContain("创建员工账号");
  expect(levels[3].text()).toContain("创建入职验收工单");
});

it.each([
  {
    steps: [
      { id: "a", operation: "identity.create_user", depends_on: ["missing"] },
    ],
  },
  {
    steps: [{ id: "a", operation: "identity.create_user", depends_on: ["a"] }],
  },
])(
  "does not invent an executable order for invalid dependencies",
  ({ steps: invalid }) => {
    const wrapper = mount(PlanDag, { props: { steps: invalid } });
    expect(wrapper.get('[role="alert"]').text()).toContain("无法确认办理顺序");
    expect(wrapper.findAll(".dag-node")).toHaveLength(0);
  },
);

it("shows risk, reversibility and the backend preview verdict", () => {
  const wrapper = mount(PlanDag, {
    props: {
      steps,
      preview: { steps: [{ step_id: "p1_invite", status: "conflict" }] },
    },
  });
  expect(wrapper.text()).toContain("不可逆");
  expect(wrapper.text()).toContain("预演：冲突");
  expect(wrapper.findAll(".dag-preview.ok")).toHaveLength(0);
});

it("colours nodes by saga group and lists the legend", () => {
  const wrapper = mount(PlanDag, { props: { steps } });
  expect(wrapper.findAll(".dag-node.g0")).toHaveLength(2);
  expect(wrapper.findAll(".dag-node.g1")).toHaveLength(2);
  expect(
    wrapper
      .findAll(".dag-legend-item")
      .map((item) => item.attributes("data-group")),
  ).toEqual(["p1_identity", "p1_access"]);
  expect(wrapper.find(".dag-legend").text()).toContain("补偿组 1");
  expect(wrapper.find(".dag-legend").text()).toContain("补偿组 2");
  expect(wrapper.findAll(".dag-deps")[0].text()).toContain(
    "步骤 1 · 创建员工账号",
  );
});

it("distinguishes deferred finance and resource checks from a passed preview", () => {
  const wrapper = mount(PlanDag, {
    props: {
      steps,
      preview: {
        steps: [
          { step_id: "p1_user", status: "pending_resource_review" },
          { step_id: "p1_invite", status: "pending_financial_review" },
        ],
      },
    },
  });
  expect(wrapper.text()).toContain("待财务核验");
  expect(wrapper.text()).toContain("待资源核验");
  expect(wrapper.findAll(".dag-preview.ok")).toHaveLength(0);
});
