// P8 工作台：四类业务入口、能力驱动导航、详情流程图与退回补充。
// 组件测试使用显式 API 替身；真实后端验收见 docs/p8-verification 与本轮 pytest 记录。
import { flushPromises, mount } from "@vue/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import App from "../src/App.vue";
import RequestDetail from "../src/RequestDetail.vue";
import { token } from "../src/session";
import { type Approval } from "../src/workflow";
import { capabilityFixture, employeeBusinesses } from "./capability-fixture";

const wrappers: Array<ReturnType<typeof mount>> = [];
const track = <T extends ReturnType<typeof mount>>(wrapper: T) => {
  wrappers.push(wrapper);
  return wrapper;
};

const identity = {
  id: "emp",
  role: "employee",
  tenant: "demo",
  can_create: true,
  can_review: false,
  can_execute: false,
  can_reconcile: false,
  can_resolve: false,
};
const caps = capabilityFixture({
  businesses: employeeBusinesses,
  can_review_requests: false,
  can_request_procurement: true,
  can_read_personnel: true,
  can_request_personnel: true,
  readable_inventory_systems: ["identity"],
  can_read_ledger: false,
  can_manage_threshold: false,
  can_confirm_personnel: false,
  can_review_handover: false,
  can_prepare_personnel: false,
  roles: ["employee"],
  managed_departments: [],
});

function app(
  capabilities: Record<string, unknown> = caps,
  onPost?: (url: string, init: any) => any,
) {
  const fetch = vi.fn(async (url: string, init: any = {}) => {
    if (onPost) {
      const custom = await onPost(url, init);
      if (custom !== undefined) return { ok: true, json: async () => custom };
    }
    let body: any = { items: [] };
    if (url.endsWith("/identity")) body = identity;
    else if (url.endsWith("/v1/workspace/capabilities")) body = capabilities;
    else if (
      url.endsWith("/onboarding/personnel") ||
      url.endsWith("/v1/personnel/personnel")
    )
      body = { items: [] };
    return { ok: true, json: async () => body };
  });
  vi.stubGlobal("fetch", fetch);
  return { wrapper: track(mount(App)), fetch };
}
async function login(wrapper: any) {
  await wrapper.get("#credential").setValue("test");
  await wrapper.get(".login-card").trigger("submit");
  await flushPromises();
}

beforeEach(() => history.replaceState(null, "", "#home"));
afterEach(() => {
  wrappers.splice(0).forEach((w) => w.unmount());
  vi.unstubAllGlobals();
});

it.each(["offboarding", "role_change"])(
  "#new自然语言%s保留可见的确认入口，再进入正确类型表单",
  async (business) => {
    history.replaceState(null, "", "#new");
    const text =
      business === "role_change" ? "本人申请转岗" : "本人申请离职交接";
    const { wrapper } = app(caps, (url, init) => {
      if (url.endsWith("/v1/plans/preview") && init.method === "POST")
        return {
          status: "personnel_intake_required",
          business_type: business,
          target_person_id: "emp",
          draft: { text },
          confirmation_required: true,
          submitted: false,
          required_fields: ["proposed_effective_at"],
        };
    });
    await login(wrapper);
    await wrapper.get("#request-message").setValue(text);
    await wrapper.get(".conversation-input form").trigger("submit");
    await flushPromises();
    const link = wrapper.get('a[href="#personnel"]');
    expect(link.isVisible()).toBe(true);
    history.replaceState(null, "", "#personnel");
    window.dispatchEvent(new HashChangeEvent("hashchange"));
    await flushPromises();
    expect(
      (wrapper.get(".personnel-form select").element as HTMLSelectElement)
        .value,
    ).toBe(business);
    expect(
      (wrapper.get('[name="text"]').element as HTMLTextAreaElement).value,
    ).toBe("");
    expect(wrapper.text()).toContain("确认将描述作为本次申请事由");
  },
);

const detailRow: Approval = {
  id: "p8-request",
  workflow_version: 2,
  requester: "emp",
  status: "awaiting_approval",
  plan_hash: "c".repeat(64),
  expires_at: "2099-01-01T00:00:00Z",
  expired: false,
  current_gate: "foundation",
  routing_status: "awaiting_approval",
  waiting_reason: "awaiting_qualified_approver",
  candidate_ids: ["lead"],
  can_decide: true,
  gates: [
    {
      gate_id: "foundation",
      ordinal: 1,
      status: "pending",
      contract: {
        steps: { s1: { operation: "identity.create_user" } },
        required_capabilities: ["team_lead.approve"],
        expires_at: "2099-01-01T00:00:00Z",
        contract_digest: "d".repeat(64),
      },
    },
  ],
  snapshot: {
    facts: { role: "前端", employees: [{}, {}] },
    plan: {
      steps: [
        {
          id: "s1",
          operation: "identity.create_user",
          depends_on: [],
          risk: "high",
        },
        {
          id: "s2",
          operation: "code.invite_member",
          depends_on: ["s1"],
          risk: "low",
        },
      ],
    },
    evidence: [{ policy_version: "procurement-seat@2026.3", chunk_id: "c-1" }],
  },
};

describe("P8 四类业务入口", () => {
  it("首页展示四类业务，切换时清除旧预览并进入对应业务", async () => {
    const { wrapper } = app();
    await login(wrapper);
    const entries = wrapper.findAll(".business-entry");
    expect(entries.map((e) => e.text())).toEqual(
      expect.arrayContaining([
        expect.stringContaining("入职资源"),
        expect.stringContaining("离职交接"),
        expect.stringContaining("采购"),
        expect.stringContaining("权限变更"),
      ]),
    );
    await entries.find((e) => e.text().includes("采购"))!.trigger("click");
    await flushPromises();
    expect(location.hash).toBe("#/workspace/procurement");
    expect(wrapper.text()).toContain("软件采购");
  });

  it("侧栏入口按服务端能力显示，而不是按角色名推断", async () => {
    const { wrapper } = app({
      ...caps,
      can_read_personnel: false,
      readable_inventory_systems: [],
      can_request_procurement: true,
    });
    await login(wrapper);
    const nav = wrapper.get('nav[aria-label="主导航"]').text();
    expect(nav).toContain("软件采购");
    expect(nav).not.toContain("人员变动");
    expect(nav).not.toContain("资产盘点");
    expect(nav).not.toContain("待我审批");
  });

  it("能力接口失败时按无职责入口处理，不放开财务或人事页面", async () => {
    const { wrapper } = app({}, (url) => {
      if (url.endsWith("/v1/workspace/capabilities"))
        throw new Error("offline");
    });
    await login(wrapper);
    expect(token.value).toBe("");
    expect(wrapper.find(".login-card").exists()).toBe(true);
    expect(wrapper.find('nav[aria-label="主导航"]').exists()).toBe(false);
    expect(wrapper.text()).not.toContain("人员变动");
    expect(wrapper.text()).not.toContain("软件采购");
    expect(wrapper.text()).not.toContain("财务职责");
  });
});

describe("P8 详情流程概览", () => {
  const api = vi.fn(async (path: string) =>
    path.includes("/events")
      ? { items: [], next_cursor: 0, has_more: false }
      : { job: null },
  );
  it("展示当前关口、等待原因、下一责任人与按依赖绘制的步骤图", async () => {
    const wrapper = track(
      mount(RequestDetail, {
        props: {
          selected: detailRow,
          busy: false,
          api,
          identity: { ...identity, can_review: true },
        },
      }),
    );
    await flushPromises();
    expect(wrapper.get(".flow-overview").text()).toContain("基础账号与邮箱");
    expect(wrapper.get(".flow-overview").text()).toContain("lead");
    expect(wrapper.get(".flow-overview").text()).toContain(
      "等待合格审批人作出决定",
    );
    expect(wrapper.find(".plan-dag").exists()).toBe(true);
    expect(wrapper.get(".approval-card").text()).toContain("创建员工账号");
    expect(wrapper.get(".approval-card").text()).toContain("2 人");
    expect(wrapper.get(".approval-card").text()).toContain("高风险 1 项");
    expect(wrapper.get(".approval-card").text()).toContain(
      "procurement-seat@2026.3",
    );
    expect(wrapper.get(".approval-card").text()).toContain(
      detailRow.plan_hash.slice(0, 12),
    );
  });

  it("拒绝要求填写原因，并明确不能冒充关联退回补正", async () => {
    const reviewer = { ...identity, id: "lead", can_review: true };
    const wrapper = track(
      mount(RequestDetail, {
        props: {
          selected: detailRow,
          busy: false,
          api,
          identity: reviewer,
        },
      }),
    );
    await flushPromises();
    const back = wrapper
      .findAll("button")
      .find((b) => b.text() === "拒绝并记录理由")!;
    expect(back.attributes("disabled")).toBeDefined();
    expect(wrapper.text()).toContain("退回补充资料");
    expect(wrapper.text()).not.toContain("拒绝即退回补充");
    await wrapper.get("section.decision textarea").setValue("请补充岗位模板");
    expect(
      wrapper
        .findAll("button")
        .find((b) => b.text() === "拒绝并记录理由")!
        .attributes("disabled"),
    ).toBeUndefined();
  });
});
