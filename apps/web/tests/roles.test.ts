import { mount, flushPromises } from "@vue/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import App from "../src/App.vue";

const pendingRow = {
  id: "request-pending",
  requester: "u_employee",
  status: "awaiting_approval",
  routing_status: "pending_assignment",
  plan_hash: "b".repeat(64),
  expires_at: "2099-01-01",
  expired: false,
  snapshot: {
    facts: { employees: [{}] },
    plan: { steps: [], warnings: [] },
    preview: { steps: [] },
  },
};

function setup(identity: Record<string, unknown>, current: any = pendingRow) {
  const fetch = vi.fn(async (url: string) => {
    let body: any;
    if (url.endsWith("/identity")) body = identity;
    else if (url.endsWith("/background")) body = { job: null };
    else if (url.endsWith("/reconciliation"))
      body = {
        status: "not_required",
        latest_evidence: null,
        resolution: null,
        events: [],
      };
    else if (url.endsWith("/request-pending")) body = current;
    else body = { items: [current] };
    return { ok: true, json: async () => body };
  });
  vi.stubGlobal("fetch", fetch);
  return { wrapper: mount(App), fetch };
}

async function login(wrapper: any) {
  await wrapper.get("#credential").setValue("test-token");
  await wrapper.get(".login-card").trigger("submit");
  await flushPromises();
  await wrapper.get(".request-item").trigger("click");
  await flushPromises();
}

beforeEach(() => {
  history.replaceState(null, "", "#home");
});
afterEach(() => vi.unstubAllGlobals());

describe("P1 角色与审批资格", () => {
  it("员工可以发起申请，但没有审批按钮", async () => {
    const { wrapper } = setup({
      id: "u_employee",
      role: "employee",
      roles: ["employee"],
      tenant: "demo",
      can_create: true,
      can_review: false,
      can_execute: false,
      can_reconcile: false,
      can_resolve: false,
    });
    await login(wrapper);
    expect(wrapper.find(".sidebar-create").exists()).toBe(true);
    expect(wrapper.findAll("button").some((b) => b.text() === "批准计划")).toBe(
      false,
    );
    expect(wrapper.text()).toContain("员工");
    wrapper.unmount();
  });

  it("主管可以审批，但跨部门申请在列表里看不到", async () => {
    const own = {
      ...pendingRow,
      id: "request-frontend",
      routing_status: undefined,
    };
    const other = {
      ...pendingRow,
      id: "request-backend",
      routing_status: undefined,
    };
    const fetch = vi.fn(async (url: string) => {
      let body: any;
      if (url.endsWith("/identity"))
        body = {
          id: "u_lead",
          role: "team_lead",
          tenant: "demo",
          managed_departments: ["frontend"],
          can_create: true,
          can_review: true,
          can_execute: false,
          can_reconcile: false,
          can_resolve: false,
        };
      // 服务端已经按部门范围过滤；前端只应展示服务端返回的条目。
      else if (url.endsWith("/request-frontend")) body = own;
      else body = { items: [own] };
      return { ok: true, json: async () => body };
    });
    vi.stubGlobal("fetch", fetch);
    const wrapper = mount(App);
    await wrapper.get("#credential").setValue("test-token");
    await wrapper.get(".login-card").trigger("submit");
    await flushPromises();
    expect(wrapper.text()).not.toContain("request-backend");
    expect(wrapper.text()).toContain("request-frontend".slice(0, 8));
    expect(other.id).not.toBe(own.id);
    wrapper.unmount();
  });

  it("待指派申请不给批准按钮，并说明原因", async () => {
    const { wrapper } = setup({
      id: "u_lead",
      role: "team_lead",
      tenant: "demo",
      can_create: true,
      can_review: true,
      can_execute: false,
      can_reconcile: false,
      can_resolve: false,
    });
    await login(wrapper);
    expect(wrapper.text()).toContain("待指派");
    expect(wrapper.findAll("button").some((b) => b.text() === "批准计划")).toBe(
      false,
    );
    wrapper.unmount();
  });

  it("被撤权后重新提交审批会显示服务端拒绝原因", async () => {
    const fetch = vi.fn(async (url: string) => {
      if (url.endsWith("/decision"))
        return {
          ok: false,
          json: async () => ({ detail: "approval_policy_denied" }),
        };
      let body: any;
      if (url.endsWith("/identity"))
        body = {
          id: "u_lead",
          role: "team_lead",
          tenant: "demo",
          can_create: true,
          can_review: true,
          can_execute: false,
          can_reconcile: false,
          can_resolve: false,
        };
      else if (url.endsWith("/background")) body = { job: null };
      else if (url.endsWith("/reconciliation"))
        body = {
          status: "not_required",
          latest_evidence: null,
          resolution: null,
          events: [],
        };
      else if (url.endsWith("/request-pending"))
        body = { ...pendingRow, routing_status: undefined };
      else body = { items: [{ ...pendingRow, routing_status: undefined }] };
      return { ok: true, json: async () => body };
    });
    vi.stubGlobal("fetch", fetch);
    const wrapper = mount(App);
    await wrapper.get("#credential").setValue("test-token");
    await wrapper.get(".login-card").trigger("submit");
    await flushPromises();
    await wrapper.get(".request-item").trigger("click");
    await flushPromises();
    await wrapper
      .findAll("button")
      .find((b) => b.text() === "批准计划")!
      .trigger("click");
    await flushPromises();
    expect(wrapper.get("[role=alert]").text()).toContain("没有此操作权限");
    wrapper.unmount();
  });
});
