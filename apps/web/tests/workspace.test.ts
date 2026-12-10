import { flushPromises, mount } from "@vue/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import App from "../src/App.vue";
import RequestForm from "../src/RequestForm.vue";
import RequestDetail from "../src/RequestDetail.vue";
import SeatRefundForm from "../src/SeatRefundForm.vue";
import { statusKey, type Approval } from "../src/workflow";
import changeFixture from "./fixtures/p8-onboarding-business-changes.json";
import { employeeBusinesses } from "./capability-fixture";

const wrappers: Array<ReturnType<typeof mount>> = [];
it.each([false, true])(
  "补正表单恢复原采购来源并只报价未付款行，聚合引用=%s",
  async (aggregate) => {
    const source = {
      snapshot: {
        onboarding_p5: p5Preview.onboarding_p5,
        procurement: {
          purpose: "原用途",
          quotes: [{ item_id: "paid" }, { item_id: "pending" }],
          source_demand: aggregate
            ? { request_id: "aggregate-original" }
            : undefined,
        },
      },
      revision_scope: {
        available: true,
        paid_cents: 499900,
        orders: [{ item_id: "paid" }],
        seats: [],
      },
    };
    const api = vi.fn(async (path: string, _init?: RequestInit) => {
      if (path.endsWith("/personnel")) return { items: [personnel] };
      if (path.endsWith("/identity")) return identity;
      if (path.endsWith("/original")) return source;
      if (path.endsWith("/catalog"))
        return {
          items: [
            { item_id: "paid", name: "原席位" },
            { item_id: "pending", name: "待购席位" },
          ],
        };
      if (path.endsWith("/quote"))
        return {
          item_id: "pending",
          name: "待购席位",
          quote: "trusted",
          total_cents: 5500,
          valid_until: "2099-01-01",
        };
      if (path.endsWith("/preview")) return p5Preview;
      throw new Error(path);
    });
    const wrapper = track(
      mount(RequestForm, {
        props: {
          busy: false,
          questions: [],
          api,
          correctionId: "correction",
          correctionSourceId: "original",
        },
      }),
    );
    await flushPromises();
    expect(wrapper.get(".personnel-option input").element.checked).toBe(true);
    await wrapper.get("form").trigger("submit");
    if (!aggregate) await click(wrapper, "获取入职采购报价");
    await wrapper.get("form").trigger("submit");
    await wrapper.get("form").trigger("submit");
    await flushPromises();
    const sent = api.mock.calls.find(([path]) => path.endsWith("/preview"))!;
    const body = JSON.parse(sent[1]!.body as string);
    expect(sent[1]!.headers).toEqual({ "Correction-Id": "correction" });
    expect(body.target_person_ids).toEqual([personnel.person_id]);
    if (aggregate) {
      expect(body.procurement).toEqual({
        demand_request_id: "aggregate-original",
      });
      expect(
        api.mock.calls.filter(([path]) => path.endsWith("/quote")),
      ).toHaveLength(0);
    } else {
      expect(body.procurement.expected_total_cents).toBe(5500);
      expect(body.procurement.lines).toEqual([
        { item_id: "paid", quantity: 1 },
        { item_id: "pending", quantity: 1, quote: "trusted" },
      ]);
      expect(
        api.mock.calls.filter(([path]) => path.endsWith("/quote")),
      ).toHaveLength(1);
    }
  },
);
it("补正来源切换后丢弃迟到旧来源，不能覆盖新目标", async () => {
  let finish!: (v: unknown) => void;
  const api = vi.fn(async (path: string) => {
    if (path.endsWith("/personnel")) return { items: [personnel] };
    if (path.endsWith("/identity")) return identity;
    if (path.endsWith("/old"))
      return await new Promise((resolve) => {
        finish = resolve;
      });
    if (path.endsWith("/new"))
      return {
        snapshot: {
          onboarding_p5: { hr_records: [{ person_id: personnel.person_id }] },
        },
      };
    throw new Error(path);
  });
  const wrapper = track(
    mount(RequestForm, {
      props: {
        busy: false,
        questions: [],
        api,
        correctionId: "one",
        correctionSourceId: "old",
      },
    }),
  );
  await flushPromises();
  expect(wrapper.get("fieldset").attributes("disabled")).toBeDefined();
  await wrapper.setProps({ correctionId: "two", correctionSourceId: "new" });
  await flushPromises();
  finish({
    snapshot: {
      onboarding_p5: { hr_records: [{ person_id: "old-hidden-person" }] },
    },
  });
  await flushPromises();
  expect(wrapper.get(".personnel-option input").element.checked).toBe(true);
  expect(wrapper.text()).not.toContain("old-hidden-person");
});
it("真实授权响应的业务值区分预演和原收据，不开放技术Trace", async () => {
  const wrapper = mount(RequestDetail, {
    props: {
      selected: row("actual-projection", "me", {
        status: "succeeded",
        business_changes:
          changeFixture.business_changes as Approval["business_changes"],
      }),
      identity: { ...identity, role: "employee" },
      busy: false,
      api: async () => ({ items: [], events: [], job: null }),
    },
  });
  wrappers.push(wrapper);
  await flushPromises();
  const changes = wrapper.get('[aria-label="业务前后变化"]');
  expect(changes.text()).toContain("批准版本预演");
  expect(changes.text()).toContain("原收据已确认");
  expect(changes.text()).toContain("权限： 不存在 → 读写");
  expect(wrapper.find("pre").exists()).toBe(false);
});
const track = <T extends ReturnType<typeof mount>>(wrapper: T) => {
  wrappers.push(wrapper);
  return wrapper;
};
const click = async (wrapper: any, text: string) => {
  await wrapper
    .findAll("button")
    .find((b: any) => b.text() === text)!
    .trigger("click");
  await flushPromises();
};
const row = (
  id: string,
  requester: string,
  extra: Partial<Approval> = {},
): Approval => ({
  id,
  requester,
  status: "awaiting_approval",
  plan_hash: "a".repeat(64),
  expired: false,
  expires_at: "2099-01-01",
  snapshot: {
    facts: { role: "前端开发", employees: [{}] },
    plan: { steps: [] },
  },
  ...extra,
});
const identity = {
  id: "me",
  role: "admin",
  tenant: "demo",
  can_create: true,
  can_review: true,
  can_execute: true,
  can_reconcile: true,
  can_resolve: true,
};
const personnel = {
  person_id: "person-zhangsan",
  display_name: "张三",
  username: "zhangsan",
  job_role: "前端开发",
  employment_start: "2026-10-30",
  employment_end: "2026-12-31",
  status: "confirmed",
  version: 4,
  confirmed_by: "hr.chen",
  confirmed_at: "2026-10-28T03:00:00Z",
  department_id: "frontend",
  repo_id: "repo_frontend",
  project_id: "project_onboarding",
  email_domain: "example.com",
  permission: "read",
  template_version: 2,
};
const p5Preview = {
  status: "awaiting_approval",
  confirmation_digest: "b".repeat(64),
  auto_confirmation: "signed-confirmation",
  facts: {
    employees: [{ name: "张三", username: "zhangsan" }],
    role: "前端开发",
    permission: "read",
  },
  plan: {
    steps: [
      { id: "p1_user", operation: "identity.create_user", arguments: {} },
      { id: "p1_mail", operation: "identity.create_mailbox", arguments: {} },
      {
        id: "p1_invite",
        operation: "code.invite_member",
        arguments: { permission: "read" },
      },
      { id: "p1_ticket", operation: "ticket.create_ticket", arguments: {} },
    ],
  },
  preview: { ok: true, dry_run: true, steps: [] },
  onboarding_p5: {
    department_id: "frontend",
    job_role: "前端开发",
    template_version: 2,
    policy_version: "caseflow.onboarding.v1",
    effective_at: "2026-10-30T01:00:00Z",
    access_expires_at: "2026-12-31T15:59:59Z",
    hr_records: [
      {
        person_id: personnel.person_id,
        version: 4,
        confirmed_by: "hr.chen",
        confirmed_at: "2026-10-28T03:00:00Z",
        employment_start: personnel.employment_start,
        employment_end: personnel.employment_end,
      },
    ],
  },
};
const input = {
  text: "请准备入职账号邮箱",
  today: "2026-10-25",
  facts: { role: "前端开发" },
};
function mockApp(
  rows: Approval[],
  handler?: (url: string, init: RequestInit) => any,
) {
  const fetch = vi.fn(async (url: string, init: RequestInit) => {
    const custom = await handler?.(url, init);
    const body =
      custom ??
      (url.endsWith("/identity")
        ? identity
        : url.endsWith("/workspace/capabilities")
          ? {
              can_review_requests: true,
              can_read_personnel: true,
              can_request_personnel: true,
              can_request_procurement: true,
              readable_inventory_systems: ["identity"],
              member_active: true,
              businesses: employeeBusinesses,
            }
          : url.endsWith("/onboarding/personnel")
            ? { items: [personnel] }
            : url.endsWith("/background")
              ? { job: null }
              : url.endsWith("/reconciliation")
                ? { status: "not_required", events: [] }
                : (rows.find((r) => url.endsWith("/" + r.id)) ?? {
                    items: rows,
                  }));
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
  vi.useRealTimers();
});

it.each([
  ['stop', '待核对停用席位'],
  ['review', '待财务核定退款'],
] as const)("从财务待办打开原单并完成 %s 后重新拉取列表、清除红点", async (action, label) => {
  const id = "paid-source";
  const approvalList = "/v1/approval-requests";
  const projection = `/v1/procurement/requests/${id}/seat-refunds`;
  const stopUrl = "/v1/assistant/seat-refund-cases/case-1/stops/seat-1";
  const resolveUrl = "/v1/procurement/manual-reviews/review-1/resolve";
  const resourceVersion = "b".repeat(64);
  const source = row(id, "employee", {
    status: "succeeded",
    business_type: "procurement",
    can_decide: false,
    business: {
      title: "原付订单", status: "succeeded", fields: [], progress: {}, approval: { can_decide: false },
      delivery: { historical_deliveries: [] },
    },
  });
  const pending = { ...source, seat_refund_todo: {
    pending_stops: action === "stop" ? 1 : 0,
    pending_reviews: action === "review" ? 1 : 0,
  } };
  let handled = false;
  let holdNextList = false;
  let finishStaleList!: () => void;
  let finishStop!: () => void;
  const { wrapper, fetch } = mockApp([], (url, init) => {
    if (url === `${approvalList}/identity`) return { ...identity, role: "finance", can_review: false };
    if (url === approvalList) {
      if (holdNextList) {
        holdNextList = false;
        return new Promise((resolve) => { finishStaleList = () => resolve({ items: [pending] }); });
      }
      return { items: [handled ? source : pending] };
    }
    if (url === `${approvalList}/${id}`) return handled ? source : pending;
    if (url === projection) return {
      cases: action === "stop" ? [{ case_id: "case-1", order_id: "order-1", seat_units: 1, status: "pending_stop", stops: [
        { seat_id: "seat-1", status: handled ? "pending" : "pending_asset_review", can_handle_stop: !handled,
          ...(handled ? { request_id: "stop-child" } : { handle_url: stopUrl }) },
      ] }] : [],
      reviews: action === "review" ? [{ review_id: "review-1", case_id: "case-1", status: handled ? "approved" : "manual_review_required",
        can_resolve: !handled, version: handled ? 2 : 1, cap_cents: 5500, ...(handled ? { approved_cents: 4800 } : {}) }] : [],
    };
    if (url === stopUrl && init.method !== "POST") return {
      seat_id: "seat-1", status: "pending_asset_review", holder_person_id: "holder-1", resource_version: resourceVersion,
    };
    if (url === stopUrl) {
      return new Promise((resolve) => { finishStop = () => {
        handled = true;
        resolve({ seat_id: "seat-1", request_id: "stop-child" });
      }; });
    }
    if (url === resolveUrl) {
      handled = true;
      return { review_id: "review-1", status: "approved", version: 2 };
    }
  });
  const nav = () => wrapper.findAll('nav[aria-label="主导航"] button').find((b) => b.text().startsWith("我的待办 · 待我审批"))!;
  const writes = () => fetch.mock.calls.filter(([, init]) => init.method === "POST");
  await login(wrapper);
  expect(nav().get(".nav-count").text()).toBe("1");
  await nav().trigger("click");
  await flushPromises();
  await wrapper.get('[aria-label="按状态筛选"]').setValue("awaiting_approval");
  const item = wrapper.get(".request-item");
  expect(item.get(".badge").text()).toBe(label);
  expect(item.text()).toContain("原付订单");
  await item.trigger("click");
  await flushPromises();
  const detail = wrapper.getComponent(RequestDetail);
  expect(detail.props("selected").id).toBe(id);
  const form = detail.getComponent(SeatRefundForm);
  const listReads = fetch.mock.calls.filter(([url]) => url === approvalList).length;
  if (action === "stop") {
    await click(form, "核对停用席位 seat-1");
    expect(form.get('[aria-label="待确认停用席位"]').text()).toContain("holder-1");
    expect(writes()).toHaveLength(0);
    expect(nav().get(".nav-count").text()).toBe("1");
    await click(form, "确认提交独立停用审批");
    // A visibility refresh can read the old list while the write is in flight.
    holdNextList = true;
    window.dispatchEvent(new Event("pageshow"));
    await flushPromises();
    expect(fetch.mock.calls.filter(([url]) => url === approvalList)).toHaveLength(listReads + 1);
    finishStop();
    await flushPromises();
    expect(nav().get(".nav-count").text()).toBe("1");
    finishStaleList();
    await flushPromises();
  } else {
    await click(form, "在线核定 review-1");
    const decision = form.get('[aria-label="独立财务裁决"]');
    await decision.get('input[type="number"]').setValue("4800");
    await decision.get("textarea").setValue("财务已核对凭证");
    await decision.trigger("submit");
    await flushPromises();
  }
  expect(writes()).toHaveLength(1);
  const [url, init] = writes()[0];
  expect(url).toBe(action === "stop" ? stopUrl : resolveUrl);
  expect(JSON.parse(init.body as string)).toEqual(action === "stop" ? { resource_version: resourceVersion } : {
    expected_version: 1, decision: "approve", amount_cents: 4800, reason: "财务已核对凭证",
  });
  const requestPaths = fetch.mock.calls.map(([url]) => url);
  expect(requestPaths.filter((url) => url === approvalList)).toHaveLength(listReads + (action === "stop" ? 2 : 1));
  expect(requestPaths.lastIndexOf(projection)).toBeLessThan(requestPaths.lastIndexOf(approvalList));
  expect(nav().find(".nav-count").exists()).toBe(false);
  await click(detail, "返回申请列表");
  expect(nav().attributes("aria-current")).toBe("page");
  expect(wrapper.find(".request-item").exists()).toBe(false);
});

describe("员工办事流程", () => {
  it("以服务端申请权限为准，无权限时禁用入口且不能通过链接打开表单", async () => {
    const { wrapper } = mockApp([], (url) =>
      url.endsWith("/identity")
        ? { ...identity, can_create: false }
        : undefined,
    );
    await login(wrapper);
    expect(wrapper.get(".sidebar-create").attributes("disabled")).toBeDefined();
    history.replaceState(null, "", "#new");
    window.dispatchEvent(new HashChangeEvent("hashchange"));
    await flushPromises();
    expect(wrapper.findComponent(RequestForm).exists()).toBe(false);
    expect(wrapper.text()).toContain("当前账号暂不能发起入职申请");
  });
  it.each([undefined, "returned-onboarding"])(
    "表单只选择可信 HR 人员，核对模板、预览后显式确认自动办理 %s",
    async (correctionId) => {
      const api = vi.fn(async (path: string) => {
        if (path === "/v1/onboarding/personnel") return { items: [personnel] };
        if (path === "/v1/approval-requests/identity") return identity;
        if (path === "/v1/plans/preview") return p5Preview;
        throw new Error(path);
      });
      const wrapper = track(
        mount(RequestForm, {
          props: {
            busy: false,
            questions: [],
            api,
            memorySelection: {
              session_id: "session-one",
              use_preferences: true,
            },
            correctionId,
          },
        }),
      );
      await flushPromises();
      await wrapper.get("form").trigger("submit");
      expect(wrapper.text()).toContain("请选择要办理的可信人事记录");
      expect(api).not.toHaveBeenCalledWith(
        "/v1/plans/preview",
        expect.anything(),
      );
      await wrapper.get('input[type="checkbox"]').setValue(true);
      await wrapper.get("form").trigger("submit");
      expect(wrapper.text()).toContain("HR 确认人");
      expect(wrapper.text()).toContain("岗位模板");
      await wrapper.get("form").trigger("submit");
      await wrapper.get("form").trigger("submit");
      await flushPromises();
      expect(wrapper.text()).toContain("计划生效");
      expect(wrapper.text()).toContain("2026");
      expect(wrapper.text()).toContain("我确认此服务端计划");
      expect(wrapper.text()).not.toContain("购买席位");
      const previewCall = api.mock.calls.find(
        ([path]) => path === "/v1/plans/preview",
      );
      expect(previewCall![1]!.headers).toEqual(
        correctionId ? { "Correction-Id": correctionId } : {},
      );
      expect(JSON.parse(previewCall![1]!.body as string)).toMatchObject({
        target_person_ids: [personnel.person_id],
        facts: {},
        memory: { session_id: "session-one", use_preferences: true },
      });
      await wrapper.get('input[type="checkbox"]').setValue(true);
      await wrapper.get("form").trigger("submit");
      expect(wrapper.text()).toContain("张三");
      expect(wrapper.emitted("submit")?.[0]?.[0]).toMatchObject({
        target_person_ids: [personnel.person_id],
        auto_execute: true,
        confirmed_plan_digest: "b".repeat(64),
        auto_confirmation: "signed-confirmation",
        memory: { session_id: "session-one", use_preferences: true },
      });
      await wrapper.setProps({
        memorySelection: { session_id: "session-two" },
      });
      expect(wrapper.text()).toContain("旧计划不能提交，请重新预览");
      expect(wrapper.text()).toContain("重新生成服务端计划");
      await wrapper.setProps({ questions: ["仓库席位不足，请更换仓库。"] });
      expect(wrapper.get("[role=alert]").text()).toContain("仓库席位不足");
    },
  );
  it("仅能选一位可信目标人员，未确认或缺模板人员不可选", async () => {
    const candidates = [
      personnel,
      {
        ...personnel,
        person_id: "pending-person",
        display_name: "未确认员工",
        status: "pending",
      },
      {
        ...personnel,
        person_id: "missing-template",
        display_name: "待配置员工",
        template_version: null,
      },
      {
        ...personnel,
        person_id: "another-department",
        display_name: "其他部门员工",
        department_id: "backend",
      },
    ];
    const api = vi.fn(async (path: string) =>
      path.endsWith("/identity") ? identity : { items: candidates },
    );
    const wrapper = track(
      mount(RequestForm, { props: { busy: false, questions: [], api } }),
    );
    await flushPromises();
    const choices = wrapper.findAll('.personnel-option input[type="checkbox"]');
    expect(choices[1].attributes("disabled")).toBeDefined();
    expect(choices[2].attributes("disabled")).toBeDefined();
    await choices[0].setValue(true);
    await choices[3].setValue(true);
    expect((choices[0].element as HTMLInputElement).checked).toBe(false);
    expect((choices[3].element as HTMLInputElement).checked).toBe(true);
    expect(wrapper.text()).toContain("1/1 人");
    expect(wrapper.find("#employee-name-1").exists()).toBe(false);
    expect(wrapper.find("#employee-username-1").exists()).toBe(false);
    expect(wrapper.find("#paid-item").exists()).toBe(false);
    expect(wrapper.find("#seat-price").exists()).toBe(false);
  });
  it("我的申请和待我审批分开，自审批和过期申请不进入主管待办", async () => {
    const rows = [
      row("mine", "me"),
      row("other", "someone"),
      row("expired", "someone", { expired: true }),
      row("done", "someone", {
        status: "approved_ready",
        execution: { status: "succeeded", steps: [] },
      }),
    ];
    const { wrapper } = mockApp(rows);
    await login(wrapper);
    await wrapper
      .get('nav[aria-label="主导航"] button:nth-child(2)')
      .trigger("click");
    await flushPromises();
    expect(wrapper.findAll(".request-item")).toHaveLength(1);
    expect(wrapper.get(".request-item").text()).toContain("mine");
    await wrapper
      .get('nav[aria-label="主导航"] button:nth-child(3)')
      .trigger("click");
    await flushPromises();
    expect(wrapper.findAll(".request-item")).toHaveLength(1);
    expect(wrapper.get(".request-item").text()).toContain("other");
    await wrapper.get('[aria-label="搜索申请"]').setValue("不存在的资源");
    expect(wrapper.findAll(".request-item")).toHaveLength(0);
    expect(wrapper.text()).toContain("没有找到匹配的申请");
    expect(statusKey(rows[2])).toBe("expired");
    expect(statusKey(rows[3])).toBe("succeeded");
  });
  it("提交网络中断时保留表单和同一幂等键，修改内容才换键", async () => {
    const attempts: any[] = [];
    const { wrapper } = mockApp([], (url, init) => {
      if (url === "/v1/approval-requests" && init.method === "POST") {
        attempts.push(init);
        throw new Error("offline");
      }
    });
    await login(wrapper);
    await click(wrapper, "发起申请");
    await click(wrapper, "使用表单填写");
    const form = wrapper.getComponent(RequestForm);
    form.vm.$emit("submit", input);
    await flushPromises();
    form.vm.$emit("submit", input);
    await flushPromises();
    expect(attempts).toHaveLength(2);
    expect(attempts[0].headers["Idempotency-Key"]).toBe(
      attempts[1].headers["Idempotency-Key"],
    );
    expect(wrapper.getComponent(RequestForm).isVisible()).toBe(true);
    form.vm.$emit("submit", { ...input, text: "请准备另一批员工的入职邮箱" });
    await flushPromises();
    expect(attempts[2].headers["Idempotency-Key"]).not.toBe(
      attempts[1].headers["Idempotency-Key"],
    );
  });
  it("浏览器后退返回列表，退出清空未提交的员工资料", async () => {
    const { wrapper } = mockApp([row("mine", "me")]);
    await login(wrapper);
    await wrapper.get(".request-item").trigger("click");
    await flushPromises();
    expect(wrapper.find(".detail-page").exists()).toBe(true);
    history.replaceState(null, "", "#requests");
    window.dispatchEvent(new HashChangeEvent("hashchange"));
    await flushPromises();
    expect(wrapper.find(".detail-page").exists()).toBe(false);
    expect(wrapper.findAll(".request-item")).toHaveLength(1);
    await click(wrapper, "发起申请");
    await click(wrapper, "使用表单填写");
    await flushPromises();
    await wrapper.get('input[type="checkbox"]').setValue(true);
    await wrapper.get("[aria-label=退出]").trigger("click");
    await login(wrapper);
    await click(wrapper, "发起申请");
    expect(
      (wrapper.get('input[type="checkbox"]').element as HTMLInputElement)
        .checked,
    ).toBe(false);
    for (const key of Object.keys(localStorage)) {
      expect(key).toMatch(/^caseflow:view:v1:/);
      expect(["assistant", "workspace"]).toContain(localStorage.getItem(key));
    }
    expect(sessionStorage.length).toBe(0);
  });
  it("办理中不会把完成阶段标记为当前步骤，已结案不能再次办理", async () => {
    const wrapper = track(
      mount(RequestDetail, {
        props: {
          selected: row("active", "me", {
            status: "approved_ready",
            executable: true,
            execution: { status: "running", steps: [] },
          }),
          identity,
          busy: false,
          api: async (path) =>
            path.endsWith("/background")
              ? { job: null }
              : {
                  status: "closed",
                  events: [],
                  resolution: {
                    decision: "accept_observed_state",
                    actor: "reviewer",
                    resolved_at: "2026-10-25",
                    reason: "已核对",
                  },
                },
        },
      }),
    );
    await flushPromises();
    expect(wrapper.get("[aria-current=step]").text()).toContain("正式办理");
    expect(wrapper.findAll("button").some((b) => b.text() === "继续办理")).toBe(
      false,
    );
    expect(wrapper.get(".next-action").text()).toContain("已人工结案");
  });
});
