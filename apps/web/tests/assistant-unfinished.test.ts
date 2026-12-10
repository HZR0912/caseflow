import { mount, flushPromises } from "@vue/test-utils";
import { afterEach, expect, it, vi } from "vitest";
import Assistant from "../src/AssistantConversation.vue";
import OnboardingAssistant from "../src/OnboardingAssistant.vue";
import { capabilityFixture, employeeBusinesses } from "./capability-fixture";

const wrappers: Array<ReturnType<typeof mount>> = [];
afterEach(() => {
  while (wrappers.length) wrappers.pop()!.unmount();
});

const sid = "00000000-0000-4000-8000-000000000001";
const root = "/v1/assistant/conversations";

function button(w: any, label: string) {
  return w.findAll("button").find((b: any) => b.text() === label);
}

function mountConv(business: string, unfinishedItems: any[], extraHandlers?: (path: string, init?: RequestInit) => any) {
  const api = vi.fn(async (path: string, init?: RequestInit): Promise<any> => {
    if (extraHandlers) {
      const handled = await extraHandlers(path, init);
      if (handled !== undefined) return handled;
    }
    if (path === root) return { items: [{ id: sid, business_type: business, version: 1 }] };
    if (path === `${root}/${sid}`)
      return {
        id: sid,
        business_type: business,
        version: 1,
        expires_at: "2099-01-01T00:00:00Z",
        turns: [{ turn_key: "t1", version: 1, content: "需要办理申请" }],
        proposals: [],
        current_revision: null,
        submissions: [],
        latest_run: null,
      };
    if (path.endsWith("/events")) return { items: [] };
    if (path.endsWith("/unfinished")) return { items: unfinishedItems };
    if (path.endsWith("/onboarding-options"))
      return {
        mode: "structured",
        interpretation: { server_date: "2026-11-17", proposed: {} },
        corrections: [
          {
            id: "corr-onb-1",
            source_id: "req-onb-1",
            ready: true,
            person_id: "emp",
            paid_cents: 0,
            retained_count: 3,
            source_demand: null,
            lines: [],
          },
        ],
        hr_entry: "/approvals#new",
        suggested_person_ids: ["emp"],
        people: [
          {
            person_id: "emp",
            display_name: "张三",
            department_id: "front",
            job_role: "engineer",
            version: 1,
            template_version: 1,
            confirmed_by: "hr",
            confirmed_at: "2026-11-17T00:00:00Z",
            employment_start: "2026-11-17",
            employment_end: "2026-12-31",
            permission: "read",
            ready: true,
            resources: [],
            requested_changes: {},
          },
        ],
      };
    if (path.endsWith("/onboarding-batch")) return null;
    if (path.endsWith("/catalog")) return { items: [] };
    if (path.endsWith("/procurement-options"))
      return {
        self_id: "emp",
        department_id: "front",
        people: [{ id: "emp", display_name: "张三", department_id: "front" }],
        catalog: [{ item_id: "ci-seat", name: "持续集成席位", vendor: "Corp" }],
        licenses: [],
        requests: [{ id: "req-proc-1", status: "blocked" }],
      };
    if (path === "/v1/approval-requests/req-proc-1")
      return {
        id: "req-proc-1",
        can_revise: true,
        snapshot: { procurement: {}, plan: { steps: [] } },
        corrections: [{ id: "corr-proc-1", source_id: "req-proc-1", result_id: null }],
        procurement_result: { retained_orders: [] },
        execution: { steps: [] },
      };
    if (path.endsWith("/turns")) return { version: 2 };
    if (path.endsWith("/quote")) return { quote: "signed-quote", total_cents: 5500 };
    if (path.endsWith("/proposals")) return { revision: 1 };
    return {};
  });
  const w = mount(Assistant, {
    props: {
      api,
      conversationId: sid,
      capabilities: capabilityFixture({ businesses: employeeBusinesses }),
    },
  });
  wrappers.push(w);
  return { w, api };
}

it("renders all 4 unfinished cases with business undo text, correct links, and no mode tag", async () => {
  const { w } = mountConv("onboarding", [
    {
      request_ref: { kind: "approval", id: "r1" },
      business_type: "onboarding",
      target: "张三",
      state: "running",
      label: "等待安全审批",
      done: [],
      remaining: ["账号"],
      case: "running",
      href: "#/workspace/requests/r1",
    },
    {
      request_ref: { kind: "approval", id: "r2" },
      business_type: "onboarding",
      target: "张三",
      state: "unknown",
      label: "结果未知，待原键核对",
      done: [],
      remaining: ["邮箱"],
      case: "unknown",
      href: "#/workspace/requests/r2",
    },
    {
      request_ref: { kind: "approval", id: "r3" },
      business_type: "onboarding",
      target: "张三",
      state: "cancelled",
      label: "原流程已停止，保留已发生效果",
      done: ["账号", "邮箱"],
      remaining: ["仓库权限", "入职工单"],
      case: "resumable",
      correction_id: "corr-3",
      retained_count: 2,
      href: "#/workspace/requests/r3",
    },
    {
      request_ref: { kind: "approval", id: "r4" },
      business_type: "onboarding",
      target: "李四",
      state: "blocked",
      label: "办理受阻，需核对",
      done: ["账号"],
      remaining: ["邮箱"],
      case: "needs_return",
      href: "#/workspace/requests/r4",
    },
  ]);
  await flushPromises();
  const notice = w.get('[aria-label="未办完申请"]');
  expect(notice.find(".mode").exists()).toBe(false);
  const text = notice.text();
  expect(text).toContain("张三的入职申请正在办理，等待安全审批。不用重新申请。");
  expect(notice.get('a[href="#/workspace/requests/r1"]').text()).toBe("查看进度");
  expect(text).toContain("有一步的结果还没确认，系统会按原记录核对。核对清楚前不能重办。");
  expect(notice.get('a[href="#/workspace/requests/r2"]').text()).toBe("去原申请核对");
  expect(text).toContain("张三的入职申请停下了。已办好：账号、邮箱；还剩：仓库权限、入职工单。");
  expect(text).toContain("要撤回已办成的部分，由 HR 或安全管理员发起入职回滚");
  expect(button(notice, "接着办剩余部分")).toBeDefined();
  expect(text).toContain("要接着办，需要先由该关口的审批人退回补正。");
  expect(notice.get('a[href="#/workspace/requests/r4"]').text()).toBe("去原申请");
  // needs_return has no continue button; only 1 continue button for r3
  expect(notice.findAll("button").filter((b) => b.text() === "接着办剩余部分")).toHaveLength(1);
});

it.each([
  { business: "onboarding", kind: "approval", path: "requests", undo: "由 HR 或安全管理员发起入职回滚" },
  { business: "procurement", kind: "approval", path: "requests", undo: "可以在采购工作区申请退款" },
  { business: "offboarding", kind: "personnel", path: "personnel", undo: "" },
  { business: "role_change", kind: "personnel", path: "personnel", undo: "由有恢复授权的人发起恢复" },
])("offers only original-request verification for a returned $business request", async ({ business, kind, path, undo }) => {
  const href = "#/workspace/" + path + "/source";
  const { w, api } = mountConv(business, [
    {
      request_ref: { kind, id: "source" },
      business_type: business,
      target: "张三",
      state: "blocked",
      done: ["其他事项"],
      remaining: [],
      case: "returned_unverified",
      href,
    },
  ]);
  await flushPromises();
  const notice = w.get('[aria-label="未办完申请"]');
  expect(notice.text()).toContain("已退回补正，暂时无法核验续办来源");
  expect(notice.text()).toContain("已办好：其他事项");
  expect(notice.text()).not.toContain("需要先由该关口的审批人退回补正");
  expect(notice.findAll("button")).toHaveLength(0);
  expect(notice.findAll("a")).toHaveLength(1);
  expect(notice.get('a[href="' + href + '"]').text()).toBe("去原申请核对");
  if (undo) expect(notice.text()).toContain(undo);
  expect(api.mock.calls.some(([, init]) => init?.method && init.method !== "GET")).toBe(false);
});

it("hides the top unfinished notice when items is empty", async () => {
  const { w } = mountConv("onboarding", []);
  await flushPromises();
  expect(w.find('[aria-label="未办完申请"]').exists()).toBe(false);
});

it("shows business-specific undo guidance for procurement and role_change", async () => {
  const proc = mountConv("procurement", [
    {
      request_ref: { kind: "approval", id: "p1" },
      business_type: "procurement",
      target: "持续集成席位",
      state: "blocked",
      label: "部分完成",
      done: ["订单"],
      remaining: ["席位"],
      case: "needs_return",
      href: "#/workspace/requests/p1",
    },
  ]);
  await flushPromises();
  expect(proc.w.get('[aria-label="未办完申请"]').text()).toContain("已付款的订单可以在采购工作区申请退款");

  const rc = mountConv("role_change", [
    {
      request_ref: { kind: "personnel", id: "rc1" },
      business_type: "role_change",
      target: "emp",
      state: "superseded",
      label: "原流程已停止，保留已发生效果",
      done: ["其他事项"],
      remaining: ["其他事项"],
      case: "resumable",
      correction_id: "corr-rc-1",
      retained_count: 1,
      href: "#/workspace/personnel/rc1",
    },
  ]);
  await flushPromises();
  expect(rc.w.get('[aria-label="未办完申请"]').text()).toContain("已改动的权限由有恢复授权的人发起恢复");
});

it("clicking 接着办剩余部分 selects onboarding correction, expands form, shows retained count, and sends correction_id", async () => {
  const { w, api } = mountConv("onboarding", [
    {
      request_ref: { kind: "approval", id: "req-onb-1" },
      business_type: "onboarding",
      target: "张三",
      state: "cancelled",
      label: "原流程已停止，保留已发生效果",
      done: ["账号", "邮箱", "入职工单"],
      remaining: ["仓库权限"],
      case: "resumable",
      correction_id: "corr-onb-1",
      retained_count: 3,
      href: "#/workspace/requests/req-onb-1",
    },
  ]);
  await flushPromises();
  await button(w, "接着办剩余部分")!.trigger("click");
  await flushPromises();

  const onb = w.get('.assistant-pane [aria-label="入职方案编辑"]');
  expect(onb.isVisible()).toBe(true);
  expect((onb.get('select').element as HTMLSelectElement)).toBeDefined();
  const selects = onb.findAll("select");
  const corrSelect = selects.find((s) =>
    Array.from((s.element as HTMLSelectElement).options).some((o) => o.value === "corr-onb-1"),
  )!;
  expect((corrSelect.element as HTMLSelectElement).value).toBe("corr-onb-1");
  expect(onb.text()).toContain("保留已办成的 3 项，本次只办剩余部分");

  await button(onb, "核对依据并预演入职方案")!.trigger("click");
  await flushPromises();
  const proposalCall = api.mock.calls.find(([p]) => p.endsWith("/proposals"))!;
  expect(JSON.parse(String(proposalCall[1]!.body)).correction_id).toBe("corr-onb-1");
});

it("clicking 接着办剩余部分 selects procurement revisionOf, expands form, shows retained count, and sends revision_of", async () => {
  const { w, api } = mountConv("procurement", [
    {
      request_ref: { kind: "approval", id: "req-proc-1" },
      business_type: "procurement",
      target: "持续集成席位",
      state: "blocked",
      label: "部分完成，剩余范围待办理",
      done: ["订单", "席位"],
      remaining: ["席位"],
      case: "resumable",
      correction_id: "corr-proc-1",
      retained_count: 2,
      href: "#/workspace/requests/req-proc-1",
    },
  ]);
  await flushPromises();
  await button(w, "接着办剩余部分")!.trigger("click");
  await flushPromises();

  const proc = w.get('.assistant-pane [aria-label="采购方案编辑"]');
  expect(proc.isVisible()).toBe(true);
  expect((proc.get('select[aria-label="原申请后继"]').element as HTMLSelectElement).value).toBe(
    "req-proc-1",
  );
  expect(proc.text()).toContain("保留已办成的 2 项，本次只办剩余部分");

  await proc.get('select[aria-label="选择商品"]').setValue("ci-seat");
  await proc.get('select[aria-label="确认使用人"]').setValue(["emp"]);
  await button(proc, "取得报价并预演新方案")!.trigger("click");
  await flushPromises();
  const proposalCall = api.mock.calls.find(([p]) => p.endsWith("/proposals"))!;
  const body = JSON.parse(String(proposalCall[1]!.body));
  expect(body.request.revision_of).toBe("req-proc-1");
  expect(body.correction_id).toBe("corr-proc-1");
});

it("clicking 接着办剩余部分 sends correction_id in /proposals for offboarding fallback and PersonnelAssistant", async () => {
  // 1. Fallback form prepare()
  const fallback = mountConv("offboarding", [
    {
      request_ref: { kind: "personnel", id: "per-1" },
      business_type: "offboarding",
      target: "emp",
      state: "superseded",
      label: "原流程已停止，保留已发生效果",
      done: ["其他事项"],
      remaining: ["其他事项"],
      case: "resumable",
      correction_id: "corr-off-1",
      retained_count: 2,
      href: "#/workspace/personnel/per-1",
    },
  ]);
  await flushPromises();
  await button(fallback.w, "接着办剩余部分")!.trigger("click");
  await flushPromises();
  expect(fallback.w.text()).toContain("保留已办成的 2 项，本次只办剩余部分");
  const inputs = fallback.w.findAll(".assistant-pane .draft-fields input");
  await inputs[0].setValue("emp");
  await inputs[1].setValue("2026-11-20T10:00");
  await button(fallback.w, "生成新方案版本")!.trigger("click");
  await flushPromises();
  const fallbackProp = fallback.api.mock.calls.find(([p]) => p.endsWith("/proposals"))!;
  expect(JSON.parse(String(fallbackProp[1]!.body)).correction_id).toBe("corr-off-1");

  // 2. PersonnelAssistant prepare()
  const withDraft = mountConv(
    "role_change",
    [
      {
        request_ref: { kind: "personnel", id: "per-2" },
        business_type: "role_change",
        target: "emp",
        state: "superseded",
        label: "原流程已停止，保留已发生效果",
        done: ["其他事项"],
        remaining: ["其他事项"],
        case: "resumable",
        correction_id: "corr-rc-2",
        retained_count: 1,
        href: "#/workspace/personnel/per-2",
      },
    ],
    (path) => {
      if (path === `${root}/${sid}`)
        return {
          id: sid,
          business_type: "role_change",
          version: 1,
          expires_at: "2099-01-01T00:00:00Z",
          turns: [{ turn_key: "t1", version: 1, content: "转岗" }],
          proposals: [],
          current_revision: null,
          submissions: [],
          latest_run: { turn_key: "t1", status: "completed" },
        };
      if (path.includes("/runs/"))
        return {
          turn_key: "t1",
          status: "completed",
          mode: "test_model",
          usage: { model_calls: 1, tool_calls: 1 },
          result: {
            observations: [],
            decision: {
              personnel_draft: {
                operation: "role_change",
                snapshot_id: "snap-1",
                templates: [],
                changes: [],
                evidence: ["e0"],
                request: {
                  business_type: "role_change",
                  target_person_id: "emp",
                  proposed_effective_at: "2026-11-20T10:00:00Z",
                  suggested_recipients: [],
                },
              },
            },
          },
        };
      if (path.includes("/personnel-draft/"))
        return {
          request: {
            business_type: "role_change",
            target_person_id: "emp",
            proposed_effective_at: "2026-11-20T10:00:00Z",
            target_department_id: "back",
            target_job_role: "engineer",
            auto_execute: true,
          },
        };
      return undefined;
    },
  );
  await flushPromises();
  await button(withDraft.w, "接着办剩余部分")!.trigger("click");
  await flushPromises();
  expect(withDraft.w.get(".personnel-assistant").text()).toContain(
    "保留已办成的 1 项，本次只办剩余部分",
  );
  await button(withDraft.w, "采用查证建议并生成方案")!.trigger("click");
  await flushPromises();
  const paProp = withDraft.api.mock.calls.find(([p]) => p.endsWith("/proposals"))!;
  expect(JSON.parse(String(paProp[1]!.body)).correction_id).toBe("corr-rc-2");
});

it("does not leak initialCorrectionId or retainedCount when switching procurement revisionOf select", async () => {
  const { w, api } = mountConv(
    "procurement",
    [
      {
        request_ref: { kind: "approval", id: "req-proc-1" },
        business_type: "procurement",
        target: "持续集成席位",
        state: "blocked",
        label: "部分完成，剩余范围待办理",
        done: ["订单"],
        remaining: ["席位"],
        case: "resumable",
        correction_id: "corr-proc-1",
        retained_count: 5,
        href: "#/workspace/requests/req-proc-1",
      },
    ],
    (path) => {
      if (path.endsWith("/procurement-options"))
        return {
          self_id: "emp",
          department_id: "front",
          people: [{ id: "emp", display_name: "张三", department_id: "front" }],
          catalog: [{ item_id: "ci-seat", name: "持续集成席位", vendor: "Corp" }],
          licenses: [],
          requests: [
            { id: "req-proc-1", status: "blocked" },
            { id: "req-proc-2", status: "cancelled" },
          ],
        };
      if (path === "/v1/approval-requests/req-proc-2")
        return {
          id: "req-proc-2",
          can_revise: true,
          snapshot: { procurement: {}, plan: { steps: [] } },
          corrections: [],
          procurement_result: { retained_orders: [] },
          execution: { steps: [] },
        };
      return undefined;
    },
  );
  await flushPromises();
  await button(w, "接着办剩余部分")!.trigger("click");
  await flushPromises();

  const proc = w.get('.assistant-pane [aria-label="采购方案编辑"]');
  expect(proc.text()).toContain("保留已办成的 5 项，本次只办剩余部分");

  await proc.get('select[aria-label="原申请后继"]').setValue("req-proc-2");
  await flushPromises();
  expect(proc.text()).not.toContain("保留已办成的");

  await proc.get('select[aria-label="选择商品"]').setValue("ci-seat");
  await proc.get('select[aria-label="确认使用人"]').setValue(["emp"]);
  await button(proc, "取得报价并预演新方案")!.trigger("click");
  await flushPromises();

  const proposalCall = api.mock.calls.find(([p]) => p.endsWith("/proposals"))!;
  const body = JSON.parse(String(proposalCall[1]!.body));
  expect(body.request.revision_of).toBe("req-proc-2");
  expect(body.correction_id).toBeUndefined();
});

it("keeps conversation UI intact when /unfinished returns an error", async () => {
  const { w } = mountConv("onboarding", [], (path) => {
    if (path.endsWith("/unfinished")) {
      return Promise.reject(Object.assign(new Error("forbidden"), { status: 403 }));
    }
    return undefined;
  });
  await flushPromises();
  expect(w.find("textarea#assistant-input").exists()).toBe(true);
  expect(w.find('[aria-label="未办完申请"]').exists()).toBe(false);
  expect(w.find('[aria-label="入职办理建议"]').exists()).toBe(true);
});

it("preserves manual onboarding correction selection across confirmHr reload and updates on resumeSeq", async () => {
  const api = vi.fn(async (path: string) => {
    if (path.endsWith("/onboarding-options"))
      return {
        mode: "structured",
        can_confirm_hr: true,
        hr_confirmation_api: "/v1/hr/confirm",
        template_confirmation_api: "/v1/template/confirm",
        interpretation: { server_date: "2026-11-17", proposed: {} },
        corrections: [
          {
            id: "corr-onb-1",
            source_id: "req-onb-1",
            ready: true,
            person_id: "emp",
            paid_cents: 0,
            retained_count: 3,
            source_demand: null,
            lines: [],
          },
          {
            id: "corr-onb-2",
            source_id: "req-onb-2",
            ready: true,
            person_id: "emp",
            paid_cents: 0,
            retained_count: 1,
            source_demand: null,
            lines: [],
          },
        ],
        hr_entry: "/approvals#new",
        suggested_person_ids: ["emp"],
        people: [
          {
            person_id: "emp",
            display_name: "张三",
            username: "zhangsan",
            department_id: "front",
            job_role: "engineer",
            version: 1,
            template_version: 1,
            confirmed_by: "hr",
            confirmed_at: "2026-11-17T00:00:00Z",
            employment_start: "2026-11-17",
            employment_end: "2026-12-31",
            permission: "read",
            ready: true,
            resources: [],
            requested_changes: { role: "senior" },
          },
        ],
      };
    if (path.endsWith("/onboarding-batch")) return null;
    if (path.endsWith("/catalog")) return { items: [] };
    if (path === "/v1/hr/confirm") return {};
    return {};
  });

  const w = mount(OnboardingAssistant, {
    props: {
      api,
      initialCorrectionId: "corr-onb-1",
      retainedCount: 3,
      resumeSeq: 1,
      conversation: {
        id: sid,
        version: 1,
        current_revision: null,
        submissions: [],
        turns: [
          {
            turn_key: "t1",
            version: 1,
            content: "入职",
            facts: {
              onboarding_draft: JSON.stringify({
                person_ids: ["emp"],
                item_ids: [],
                correction_id: "corr-onb-1",
                purpose: "入职",
              }),
            },
          },
        ],
      },
    },
  });
  wrappers.push(w);
  await flushPromises();

  const corrSelect = w
    .findAll("select")
    .find((s) =>
      Array.from((s.element as HTMLSelectElement).options).some((o) => o.value === "corr-onb-2"),
    )!;
  expect((corrSelect.element as HTMLSelectElement).value).toBe("corr-onb-1");

  await corrSelect.setValue("corr-onb-2");
  await flushPromises();
  expect((corrSelect.element as HTMLSelectElement).value).toBe("corr-onb-2");

  await button(w, "以当前 HR 身份确认所选人事日期与岗位")!.trigger("click");
  await flushPromises();
  expect((corrSelect.element as HTMLSelectElement).value).toBe("corr-onb-2");

  await w.setProps({ resumeSeq: 2 });
  await flushPromises();
  expect((corrSelect.element as HTMLSelectElement).value).toBe("corr-onb-1");
});

it("allows clearing selectedUnfinished back to a fresh submission for offboarding and role_change", async () => {
  const { w, api } = mountConv("offboarding", [
    {
      request_ref: { kind: "personnel", id: "per-1" },
      business_type: "offboarding",
      target: "emp",
      state: "superseded",
      label: "原流程已停止，保留已发生效果",
      done: ["其他事项"],
      remaining: ["其他事项"],
      case: "resumable",
      correction_id: "corr-off-1",
      retained_count: 2,
      href: "#/workspace/personnel/per-1",
    },
  ]);
  await flushPromises();
  await button(w, "接着办剩余部分")!.trigger("click");
  await flushPromises();

  expect(w.text()).toContain("保留已办成的 2 项，本次只办剩余部分");
  const resetBtn = button(w, "改回新办理");
  expect(resetBtn).toBeDefined();
  await resetBtn!.trigger("click");
  await flushPromises();

  expect(w.text()).not.toContain("保留已办成的");
  const inputs = w.findAll(".assistant-pane .draft-fields input");
  await inputs[0].setValue("emp");
  await inputs[1].setValue("2026-11-20T10:00");
  await button(w, "生成新方案版本")!.trigger("click");
  await flushPromises();

  const proposalCall = api.mock.calls.find(([p]) => p.endsWith("/proposals"))!;
  expect(JSON.parse(String(proposalCall[1]!.body)).correction_id).toBeUndefined();
});
