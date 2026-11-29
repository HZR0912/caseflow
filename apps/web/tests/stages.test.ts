import { flushPromises, mount } from "@vue/test-utils";
import { describe, expect, it, vi } from "vitest";
import RequestDetail from "../src/RequestDetail.vue";
import StageTimeline from "../src/StageTimeline.vue";
import ConversationPanel from "../src/ConversationPanel.vue";
import { statusKey, type Approval } from "../src/workflow";

const personnel = {
  person_id: "person-1",
  display_name: "张三",
  username: "zhangsan",
  job_role: "前端开发",
  employment_start: "2026-10-30",
  employment_end: "2026-12-31",
  status: "confirmed",
  version: 2,
  confirmed_by: "hr-1",
  confirmed_at: "2026-10-29T03:00:00Z",
  department_id: "frontend",
  repo_id: "repo-frontend",
  project_id: "project-onboarding",
  email_domain: "example.com",
  permission: "read",
  template_version: 3,
};
const onboarding = {
  department_id: "frontend",
  job_role: "前端开发",
  template_version: 3,
  policy_version: "caseflow.onboarding.v1",
  effective_at: "2098-10-30T01:00:00Z",
  access_expires_at: "2098-12-31T15:59:59Z",
  hr_records: [
    {
      person_id: "person-1",
      version: 2,
      confirmed_by: "hr-1",
      confirmed_at: "2026-10-29T03:00:00Z",
    },
  ],
};

const row: Approval = {
  id: "stage-request",
  workflow_version: 2,
  auto_execute: true,
  requester: "employee",
  plan_hash: "a".repeat(64),
  status: "awaiting_approval",
  expires_at: "2099-01-01T00:00:00Z",
  expired: false,
  current_gate: "access",
  can_decide: true,
  candidate_ids: ["security"],
  waiting_reason: "awaiting_qualified_approver",
  gates: [
    {
      gate_id: "foundation",
      ordinal: 1,
      status: "completed",
      contract: { required_capabilities: ["team_lead.approve"] },
      decision: { actor: "lead", decision: "approve", reason: "checked" },
    },
    {
      gate_id: "access",
      ordinal: 2,
      status: "pending",
      contract: { required_capabilities: ["security_admin.approve"] },
    },
  ],
  snapshot: {
    facts: {},
    onboarding_p5: onboarding,
    plan: { steps: [] },
    preview: {
      steps: [{ step_id: "p1_invite", status: "pending_resource_review" }],
    },
  },
  execution: { status: "stage_completed", steps: [] },
};
const event = {
  id: 1,
  gate_id: "foundation",
  step_id: "p1_user",
  actor: "svc:workflow",
  status: "succeeded",
  summary: {},
  created_at: "2026-10-28T00:00:00Z",
};

describe("阶段办理与业务时间线", () => {
  it("完成结果将冻结警告保留为折叠的历史预演，不冒充当前状态", async () => {
    const selected = structuredClone(row);
    selected.status = "succeeded";
    selected.snapshot.plan.warnings = [
      "仅预演：尚未创建业务资源；审批通过后才能正式执行。",
    ];
    const wrapper = mount(RequestDetail, {
      props: {
        selected,
        identity: { id: "employee", role: "employee", tenant: "test" },
        busy: false,
        api: vi.fn(async () => ({
          items: [],
          next_cursor: 0,
          has_more: false,
        })),
      },
    });
    await flushPromises();
    const historical = wrapper.get('details[aria-label="提交时预演记录"]');
    expect(historical.attributes("open")).toBeUndefined();
    expect(historical.text()).toContain("仅预演：尚未创建业务资源");
    expect(wrapper.text()).toContain("本次办理的批准范围");
    expect(selected.snapshot.plan.warnings).toEqual([
      "仅预演：尚未创建业务资源；审批通过后才能正式执行。",
    ]);
    wrapper.unmount();
  });
  it("真实关口状态优先于前一阶段结果，显示独立审批卡而不要求再次开工", async () => {
    const api = vi.fn(async (path: string) =>
      path.includes("/events")
        ? { items: [event], next_cursor: 1, has_more: false }
        : { job: null },
    );
    const wrapper = mount(RequestDetail, {
      props: {
        selected: row,
        busy: false,
        api,
        identity: {
          id: "security",
          role: "security_admin",
          tenant: "test",
          can_review: true,
          can_execute: true,
          can_reconcile: false,
          can_resolve: false,
        },
      },
    });
    await flushPromises();
    expect(statusKey(row)).toBe("awaiting_approval");
    expect(wrapper.text()).toContain("独立安全审批人");
    expect(wrapper.text()).toContain("业务时间线");
    expect(wrapper.text()).toContain("待资源核验");
    expect(wrapper.text()).toContain("HR 记录 v2");
    expect(wrapper.text()).toContain("岗位模板 v3");
    expect(wrapper.text()).toContain("Asia/Shanghai");
    expect(wrapper.text()).toContain("尚未到计划生效时间");
    expect(wrapper.text()).toContain("p1_user");
    expect(wrapper.findAll("button").some((b) => b.text() === "开始办理")).toBe(
      false,
    );
    await wrapper
      .findAll("button")
      .find((b) => b.text() === "批准计划")!
      .trigger("click");
    expect(wrapper.emitted("decide")?.[0]).toEqual(["approve"]);
    wrapper.unmount();
  });

  it("按游标恢复时间线，撤权后清除已经显示的事件", async () => {
    const api = vi
      .fn()
      .mockResolvedValueOnce({ items: [event], next_cursor: 1, has_more: true })
      .mockResolvedValueOnce({
        items: [{ ...event, id: 2, step_id: "p1_mail" }],
        next_cursor: 2,
        has_more: false,
      });
    const wrapper = mount(StageTimeline, { props: { selected: row, api } });
    await flushPromises();
    expect(api.mock.calls[1][0]).toContain("after=1");
    expect(wrapper.text()).toContain("p1_user");
    api.mockRejectedValueOnce(new Error("subject_inactive"));
    await wrapper.setProps({ selected: { ...row, status: "blocked" } });
    await flushPromises();
    expect(wrapper.text()).toContain("subject_inactive");
    expect(wrapper.text()).not.toContain("p1_user");
    wrapper.unmount();
  });

  it("源申请单独展示已确认的独立回滚与收据，保留正向失败记录", async () => {
    const journal = {
      status: "blocked",
      steps: [
        {
          step_id: "p1_user",
          operation: "identity.create_user",
          status: "succeeded",
          attempts: 1,
        },
      ],
      summary: { retained: ["p1_user"], failed: ["p1_mail"], compensated: [] },
    };
    const selected: Approval = {
      ...row,
      status: "blocked",
      execution: journal,
      related_rollbacks: [
        {
          request_id: "independent-rollback",
          status: "succeeded",
          confirmed_steps: [
            {
              step_id: "disable",
              operation: "identity.soft_disable",
              status: "succeeded",
              receipt_key: "receipt:confirmed",
            },
          ],
        },
      ],
    };
    const originalJournal = JSON.stringify(journal);
    const api = vi.fn(async (path: string) =>
      path.includes("/events")
        ? {
            items: [
              {
                ...event,
                status: "rollback_completed",
                summary: {
                  rollback_request_id: "independent-rollback",
                  confirmed_steps: [{ operation: "identity.soft_disable" }],
                },
              },
            ],
            next_cursor: 1,
            has_more: false,
          }
        : { job: null },
    );
    const wrapper = mount(RequestDetail, {
      props: {
        selected,
        busy: false,
        api,
        identity: {
          id: "employee",
          role: "employee",
          tenant: "test",
          can_review: false,
          can_execute: false,
          can_reconcile: false,
          can_resolve: false,
        },
      },
    });
    await flushPromises();
    expect(wrapper.get('[aria-label="独立回滚结果"]').text()).toContain(
      "回滚已完成",
    );
    expect(wrapper.get('[aria-label="独立回滚结果"]').text()).toContain(
      "软封禁本次账号",
    );
    expect(wrapper.get('[aria-label="独立回滚结果"]').text()).toContain(
      "receipt:confirmed",
    );
    expect(wrapper.get('[aria-label="业务时间线"]').text()).toContain(
      "回滚已完成",
    );
    expect(wrapper.get('[aria-label="业务时间线"]').text()).toContain(
      "已确认 1 项回滚效果",
    );
    expect(wrapper.text()).toContain("正向办理的原始记录");
    expect(wrapper.text()).toContain("p1_mail");
    expect(JSON.stringify(journal)).toBe(originalJournal);
    expect(selected.status).toBe("blocked");
    wrapper.unmount();
  });

  it("员工必须显式确认自动办理，提交绑定服务端预演摘要", async () => {
    const preview = vi.fn().mockResolvedValue({
      status: "awaiting_approval",
      confirmation_digest: "b".repeat(64),
      auto_confirmation: "server-confirmation",
      onboarding_p5: onboarding,
      plan: {
        steps: [
          { id: "user", operation: "identity.create_user", arguments: {} },
          {
            id: "invite",
            operation: "code.invite_member",
            arguments: { permission: "read" },
          },
        ],
      },
    });
    const wrapper = mount(ConversationPanel, {
      props: {
        busy: false,
        preview,
        api: async (path) =>
          path.endsWith("/identity")
            ? { id: "employee" }
            : { items: [personnel] },
      },
      global: { stubs: { PlanPreview: true } },
    });
    await flushPromises();
    await wrapper.get(".personnel-picker input[type=checkbox]").setValue(true);
    await wrapper
      .get("#request-message")
      .setValue("为员工办理入职账号和代码权限");
    await wrapper.get(".conversation-input form").trigger("submit");
    await flushPromises();
    const checkbox = wrapper
      .findAll('input[type="checkbox"]')
      .find((c) =>
        c.element.parentElement?.textContent?.includes("主管批准普通权限"),
      )!;
    expect((checkbox.element as HTMLInputElement).checked).toBe(false);
    await checkbox.setValue(true);
    await wrapper
      .findAll("button")
      .find((b) => b.text() === "确认计划并提交审批")!
      .trigger("click");
    expect(wrapper.emitted("submit")?.[0]?.[0]).toMatchObject({
      auto_execute: true,
      confirmed_plan_digest: "b".repeat(64),
      target_person_ids: [personnel.person_id],
    });
    wrapper.unmount();
  });
});
