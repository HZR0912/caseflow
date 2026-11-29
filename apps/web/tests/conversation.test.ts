import { flushPromises, mount } from "@vue/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import App from "../src/App.vue";
import ConversationPanel from "../src/ConversationPanel.vue";
import { capabilityFixture, employeeBusinesses } from "./capability-fixture";

const wrappers: ReturnType<typeof mount>[] = [];
const track = (w: ReturnType<typeof mount>) => {
  wrappers.push(w);
  return w;
};
const click = async (wrapper: any, text: string) => {
  const button = wrapper.findAll("button").find((b: any) => b.text() === text)!;
  if (button.attributes("type") === "submit")
    await wrapper.get(".conversation-input form").trigger("submit");
  else await button.trigger("click");
  await flushPromises();
};
const plan = {
  status: "awaiting_approval",
  confirmation_digest: "b".repeat(64),
  auto_confirmation: "signed-confirmation",
  facts: {
    employees: [{ name: "[PERSON_1]", username: "[ACCOUNT_1]" }],
    role: "前端",
    permission: "read",
  },
  plan: {
    steps: [
      {
        id: "p1_user",
        operation: "identity.create_user",
        risk: "medium",
        rollback: "停用账号",
      },
      { id: "p1_mail", operation: "identity.create_mailbox", arguments: {} },
      {
        id: "p1_invite",
        operation: "code.invite_member",
        arguments: { permission: "read" },
      },
      { id: "p1_ticket", operation: "ticket.create_ticket", arguments: {} },
    ],
    warnings: ["不会定时回收权限"],
  },
  preview: {
    ok: true,
    dry_run: true,
    steps: [{ step_id: "p1_user", status: "ok" }],
  },
  evidence: [
    { chunk_id: "policy1", citation: "入职制度", quote: "最小必要权限" },
  ],
  onboarding_p5: {
    department_id: "frontend",
    job_role: "前端",
    template_version: 2,
    policy_version: "caseflow.onboarding.v1",
    effective_at: "2026-10-30T01:00:00Z",
    access_expires_at: "2026-12-31T15:59:59Z",
    hr_records: [
      {
        person_id: "person-1",
        version: 2,
        confirmed_by: "hr-1",
        confirmed_at: "2026-10-28T03:00:00Z",
      },
    ],
  },
};
const person = {
  person_id: "person-1",
  display_name: "张三",
  username: "zhangsan",
  job_role: "前端",
  employment_start: "2026-10-30",
  employment_end: "2026-12-31",
  status: "confirmed",
  version: 2,
  confirmed_by: "hr-1",
  confirmed_at: "2026-10-28T03:00:00Z",
  department_id: "frontend",
  repo_id: "repo-frontend",
  project_id: "project-onboarding",
  email_domain: "example.com",
  permission: "read",
  template_version: 2,
};
const setup = (preview = vi.fn().mockResolvedValue(plan)) => {
  const api = vi.fn(async (path: string) => {
    if (path === "/v1/approval-requests/identity") return { id: "requester" };
    if (path === "/v1/onboarding/personnel") return { items: [person] };
    throw new Error(`unexpected API path: ${path}`);
  });
  return {
    preview,
    api,
    wrapper: track(
      mount(ConversationPanel, { props: { busy: false, preview, api } }),
    ),
  };
};
async function selectTarget(wrapper: any) {
  await flushPromises();
  await wrapper.get(".personnel-picker input[type=checkbox]").setValue(true);
  await flushPromises();
}
async function send(wrapper: any, text: string) {
  await wrapper.get("#request-message").setValue(text);
  await wrapper.get(".conversation-input form").trigger("submit");
  await flushPromises();
}
beforeEach(() => history.replaceState(null, "", "#home"));
afterEach(() => {
  wrappers.splice(0).forEach((w) => w.unmount());
  vi.unstubAllGlobals();
});

describe("自然语言办事", () => {
  it("自由文字不能代替可信目标人员，未选择人事记录时不发送预览", async () => {
    const { wrapper, preview } = setup();
    await flushPromises();
    await send(wrapper, "帮任意员工(anyuser)创建账号并开通管理员权限");
    expect(preview).not.toHaveBeenCalled();
    expect(wrapper.text()).toContain("请先选择一条已确认的人事记录");
    expect(wrapper.emitted("submit")).toBeUndefined();
  });
  it("将原始需求和补充分别传给预演，不回填脱敏字段，确认后才提交", async () => {
    const preview = vi
      .fn()
      .mockResolvedValueOnce({
        status: "clarify",
        questions: ["请补充岗位或资源说明"],
      })
      .mockResolvedValue(plan);
    const { wrapper } = setup(preview);
    await selectTarget(wrapper);
    await send(wrapper, "下周一来 1 个实习生，做前端的，麻烦准备入职环境。");
    expect(wrapper.text()).toContain("请补充岗位或资源说明");
    expect(wrapper.emitted("submit")).toBeUndefined();
    await send(wrapper, "张三(zhangsan)，权限 read。");
    const sent = preview.mock.calls[1][0];
    expect(sent.text).toContain("下周一来 1 个实习生");
    expect(sent.followups).toEqual(["张三(zhangsan)，权限 read。"]);
    expect(sent.facts).toEqual({});
    expect(sent.target_person_ids).toEqual([person.person_id]);
    expect(wrapper.text()).toContain("预演通过");
    expect(wrapper.text()).toContain("最小必要权限");
    expect(wrapper.text()).toContain("岗位模板 v2");
    expect(wrapper.text()).toContain("计划生效");
    await wrapper
      .findAll('input[type="checkbox"]')
      .find((c) =>
        c.element.parentElement?.textContent?.includes("主管批准普通权限"),
      )!
      .setValue(true);
    await click(wrapper, "确认计划并提交审批");
    expect(wrapper.emitted("submit")?.[0]?.[0]).toMatchObject({
      ...sent,
      auto_execute: true,
      confirmed_plan_digest: plan.confirmation_digest,
      auto_confirmation: plan.auto_confirmation,
    });
    expect(JSON.stringify(wrapper.emitted("submit"))).not.toContain(
      "[PERSON_1]",
    );
  });
  it("未发送的修改、编辑历史和记忆选择都会禁止提交旧计划", async () => {
    const { wrapper, preview } = setup();
    await selectTarget(wrapper);
    await send(wrapper, "请准备员工入职账号邮箱");
    const confirm = () =>
      wrapper.findAll("button").find((b) => b.text() === "确认计划并提交审批")!;
    expect(confirm().attributes("disabled")).toBeDefined();
    await wrapper
      .findAll('input[type="checkbox"]')
      .find((c) =>
        c.element.parentElement?.textContent?.includes("主管批准普通权限"),
      )!
      .setValue(true);
    expect(confirm().attributes("disabled")).toBeUndefined();
    await wrapper.get("#request-message").setValue("权限改成只读");
    expect(confirm().attributes("disabled")).toBeDefined();
    await wrapper.get("#request-message").setValue("");
    await wrapper.get("#turn-0").setValue("请为另一批员工办理入职");
    expect(confirm().attributes("disabled")).toBeDefined();
    await click(wrapper, "重新预演");
    await wrapper
      .findAll('input[type="checkbox"]')
      .find((c) =>
        c.element.parentElement?.textContent?.includes("使用组织默认资料"),
      )!
      .setValue(true);
    expect(confirm().attributes("disabled")).toBeDefined();
    await click(wrapper, "重新预演");
    expect(preview.mock.calls.at(-1)?.[0].memory.use_organization).toBe(true);
    expect(confirm().attributes("disabled")).toBeUndefined();
  });
  it.each([
    "blocked",
    "denied",
    "human_review",
    "preview_unavailable",
    "evidence_only",
    "unknown",
  ])("%s 不显示审批提交操作", async (status) => {
    const { wrapper } = setup(vi.fn().mockResolvedValue({ ...plan, status }));
    await selectTarget(wrapper);
    await send(wrapper, "请检查我的需求");
    expect(
      wrapper.findAll("button").some((b) => b.text() === "确认计划并提交审批"),
    ).toBe(false);
    expect(wrapper.emitted("submit")).toBeUndefined();
  });
  it("网络错误后原文仍在，重试不会把同一轮追加两次", async () => {
    const preview = vi
      .fn()
      .mockRejectedValueOnce(new Error("网络中断"))
      .mockResolvedValue(plan);
    const { wrapper } = setup(preview);
    await selectTarget(wrapper);
    await send(wrapper, "请准备入职账号邮箱");
    expect(wrapper.text()).toContain("网络中断");
    await click(wrapper, "重新预演");
    expect(preview.mock.calls[1][0]).toEqual(preview.mock.calls[0][0]);
    expect(wrapper.findAll(".conversation-turns > li")).toHaveLength(1);
  });
  it("目标人员改变使已确认计划失效，不能复用旧目标的确认凭证", async () => {
    const { wrapper } = setup();
    await selectTarget(wrapper);
    await send(wrapper, "请按模板办理已选择人员的入职");
    const checkbox = wrapper
      .findAll('input[type="checkbox"]')
      .find((c) =>
        c.element.parentElement?.textContent?.includes("主管批准普通权限"),
      )!;
    await checkbox.setValue(true);
    const confirm = wrapper
      .findAll("button")
      .find((b) => b.text() === "确认计划并提交审批")!;
    expect(confirm.attributes("disabled")).toBeUndefined();
    await wrapper.get(".personnel-picker input[type=checkbox]").setValue(false);
    expect(confirm.attributes("disabled")).toBeDefined();
    expect(wrapper.text()).toContain("请重新预演后再提交审批");
    await confirm.trigger("click");
    expect(wrapper.emitted("submit")).toBeUndefined();
  });
  it("切换可信目标会替换原选择，预览中始终仅有一人", async () => {
    const preview = vi.fn().mockResolvedValue(plan);
    const second = { ...person, person_id: "person-2", display_name: "李四" };
    const api = vi.fn(async (path: string) =>
      path === "/v1/approval-requests/identity"
        ? { id: "requester" }
        : { items: [person, second] },
    );
    const wrapper = track(
      mount(ConversationPanel, { props: { busy: false, preview, api } }),
    );
    await flushPromises();
    const choices = wrapper.findAll(".personnel-picker input[type=checkbox]");
    await choices[0].setValue(true);
    await choices[1].setValue(true);
    expect((choices[0].element as HTMLInputElement).checked).toBe(false);
    expect((choices[1].element as HTMLInputElement).checked).toBe(true);
    await send(wrapper, "请办理当前已选人员入职");
    expect(preview.mock.calls[0][0].target_person_ids).toEqual(["person-2"]);
    expect(wrapper.text()).toContain("1/1");
  });
  it("提交时再次预演发现冲突，显示问题并撤销旧确认", async () => {
    const { wrapper } = setup();
    await selectTarget(wrapper);
    await send(wrapper, "请准备入职账号邮箱");
    await wrapper
      .findAll('input[type="checkbox"]')
      .find((c) =>
        c.element.parentElement?.textContent?.includes("主管批准普通权限"),
      )!
      .setValue(true);
    await click(wrapper, "确认计划并提交审批");
    await wrapper.setProps({
      submissionResult: {
        status: "clarify",
        questions: ["邮箱已存在，请核对账号"],
      },
    });
    expect(wrapper.text()).toContain("邮箱已存在，请核对账号");
    expect(
      wrapper.findAll("button").some((b) => b.text() === "确认计划并提交审批"),
    ).toBe(false);
  });
  it("旧办理入口可输入，调用真实路径并保留提交重试键，退出清空对话", async () => {
    history.replaceState(null, "", "#new");
    const approvals: RequestInit[] = [],
      previews: any[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init: RequestInit) => {
        let body: any = { items: [] };
        if (url.endsWith("/identity"))
          body = { id: "me", role: "admin", tenant: "test", can_create: true };
        if (url.endsWith("/onboarding/personnel")) body = { items: [person] };
        if (url.endsWith("/workspace/capabilities"))
          body = capabilityFixture({ businesses: employeeBusinesses });
        if (url.endsWith("/plans/preview")) {
          previews.push(JSON.parse(init.body as string));
          body = plan;
        }
        if (url === "/v1/approval-requests" && init.method === "POST") {
          approvals.push(init);
          throw new Error("connection lost");
        }
        return { ok: true, json: async () => body };
      }),
    );
    const wrapper = track(mount(App));
    const login = async () => {
      await wrapper.get("#credential").setValue("test");
      await wrapper.get(".login-card").trigger("submit");
      await flushPromises();
    };
    await login();
    expect(wrapper.get("#request-message").isVisible()).toBe(true);
    await selectTarget(wrapper);
    await send(wrapper, "帮张三(zhangsan)准备入职账号邮箱");
    expect(approvals).toHaveLength(0);
    await wrapper
      .findAll('input[type="checkbox"]')
      .find((c) =>
        c.element.parentElement?.textContent?.includes("主管批准普通权限"),
      )!
      .setValue(true);
    await click(wrapper, "确认计划并提交审批");
    await click(wrapper, "确认计划并提交审批");
    expect(approvals).toHaveLength(2);
    expect(JSON.parse(approvals[0].body as string)).toMatchObject({
      ...previews[0],
      auto_execute: true,
      confirmed_plan_digest: plan.confirmation_digest,
      auto_confirmation: plan.auto_confirmation,
      target_person_ids: [person.person_id],
    });
    expect((approvals[0].headers as any)["Idempotency-Key"]).toEqual(
      (approvals[1].headers as any)["Idempotency-Key"],
    );
    await wrapper.get('[aria-label="退出"]').trigger("click");
    await login();
    await wrapper.get(".sidebar-create").trigger("click");
    await flushPromises();
    expect(wrapper.findAll(".conversation-turns > li")).toHaveLength(0);
    expect(
      (
        wrapper.get(".personnel-picker input[type=checkbox]")
          .element as HTMLInputElement
      ).checked,
    ).toBe(false);
    expect(
      (wrapper.get("#request-message").element as HTMLTextAreaElement).value,
    ).toBe("");
    expect(sessionStorage.length).toBe(0);
    for (const key of Object.keys(localStorage)) {
      expect(key).toMatch(/^caseflow:view:v1:/);
      expect(["assistant", "workspace"]).toContain(localStorage.getItem(key));
    }
  });
});
