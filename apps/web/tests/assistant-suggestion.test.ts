// r6：助手里的表单改为“建议 + 一键生成”，表单默认收起；未配置模型时提示使用工作台。
import { mount, flushPromises } from "@vue/test-utils";
import { afterEach, expect, it, vi } from "vitest";
import Assistant from "../src/AssistantConversation.vue";
import OnboardingAssistant from "../src/OnboardingAssistant.vue";
import ProcurementAssistant from "../src/ProcurementAssistant.vue";
import { capabilityFixture } from "./capability-fixture";

const wrappers: Array<ReturnType<typeof mount>> = [];
afterEach(() => {
  while (wrappers.length) wrappers.pop()!.unmount();
});
function button(w: any, label: string) {
  return w.findAll("button").find((b: any) => b.text() === label);
}
function formOpen(w: any) {
  return w.find(".assistant-pane .draft-fields").exists() || w.find("details.form-fallback[open]").exists();
}

function procurement(modelSelection: any, extra: any = {}) {
  const api = vi.fn(async (path: string, _init?: RequestInit): Promise<any> => {
    if (path.endsWith("/procurement-options"))
      return {
        department_id: "front",
        people: [
          { id: "emp", display_name: "演示员工", department_id: "front" },
          { id: "peer", display_name: "同事甲", department_id: "front" },
        ],
        catalog: [{ item_id: "ci-seat", name: "持续集成席位", vendor: "Corp" }],
        licenses: [],
        requests: [],
      };
    if (path.endsWith("/turns")) return { version: 2 };
    if (path.endsWith("/quote")) return { quote: "signed", total_cents: 5500 };
    return {};
  });
  const w = mount(ProcurementAssistant, {
    props: {
      api,
      modelSelection,
      conversation: {
        id: "s",
        version: 1,
        submissions: [],
        // 文字里带商品编号：关键词匹配会预填表单，但不能当作建议展示。
        turns: [{ version: 1, content: "需要 ci-seat 一席。" }],
      },
      ...extra,
    },
  });
  wrappers.push(w);
  return { w, api };
}
const draft = (overrides: any = {}) => ({
  purpose: "研发构建",
  quantity: 1,
  item_ids: ["ci-seat"],
  assignee_ids: ["emp"],
  ...overrides,
});

it("采购：建议完整时用一句话写明并一键生成办理单，表单收起", async () => {
  const { w, api } = procurement(draft());
  await flushPromises();
  const text = w.text();
  for (const part of ["模型建议", "持续集成席位 1 席", "演示员工", "研发构建"])
    expect(text).toContain(part);
  expect(formOpen(w)).toBe(false);
  await button(w, "按此建议生成办理单")!.trigger("click");
  await flushPromises();
  expect(api.mock.calls.map(([p]) => p).slice(-3)).toEqual([
    "/v1/assistant/conversations/s/turns",
    "/v1/procurement/quote",
    "/v1/assistant/conversations/s/proposals",
  ]);
  const body = JSON.parse(String(api.mock.calls.at(-1)![1]!.body));
  expect(body.request.purpose).toBe("研发构建");
  expect(body.request.lines).toMatchObject([
    { item_id: "ci-seat", quantity: 1, assignee_ids: ["emp"] },
  ]);
  expect(w.emitted("changed")).toHaveLength(1);
});

it("采购：只差使用人时在对话里点选，不展开表单", async () => {
  const { w, api } = procurement(draft({ assignee_ids: [] }));
  await flushPromises();
  expect(w.text()).toContain("这一席给谁用？");
  expect(button(w, "按此建议生成办理单")).toBeUndefined();
  expect(formOpen(w)).toBe(false);
  await button(w, "演示员工（front）")!.trigger("click");
  expect(w.text()).toContain("演示员工");
  expect(button(w, "按此建议生成办理单")).toBeDefined();
  // 点选只改本地选择，不产生写入。
  expect(api.mock.calls.every(([, init]) => !init?.method)).toBe(true);
});

it("采购：建议不完整且无法点选时自动展开表单并说明还差什么", async () => {
  const { w } = procurement(draft({ quantity: 2, assignee_ids: [] }));
  await flushPromises();
  expect(formOpen(w)).toBe(true);
  expect(w.text()).toContain("还差使用人");
  expect(button(w, "按此建议生成办理单")).toBeUndefined();
});

it("采购：建议句子不重复句末标点", async () => {
  const { w } = procurement(draft({ purpose: "研发构建。" }));
  await flushPromises();
  expect(w.text()).toContain("用途：研发构建。");
  expect(w.text()).not.toContain("。。");
});

it("采购：未配置模型时不把关键词匹配当建议，不摊开表单，也不出现点选", async () => {
  const { w } = procurement(undefined, { modelAvailable: false });
  await flushPromises();
  expect(formOpen(w)).toBe(false);
  expect(w.text()).not.toContain("这一席给谁用");
  // 关键词匹配仍然预填了收起的表单。
  expect(
    (w.get('select[aria-label="选择商品"]').element as HTMLSelectElement).value,
  ).toBe("ci-seat");
  expect(w.get("details.form-fallback > summary").text()).toBe("改用表单填写");
  expect(w.find(".choices").exists()).toBe(false);
  expect(button(w, "按此建议生成办理单")).toBeUndefined();
});

function onboarding(suggested: string[]) {
  const api = vi.fn(async (path: string, _init?: RequestInit): Promise<any> => {
    if (path.endsWith("/onboarding-options"))
      return {
        mode: "structured",
        interpretation: { server_date: "2026-11-06", proposed: {} },
        corrections: [],
        hr_entry: "/approvals#new",
        suggested_person_ids: suggested,
        people: [
          {
            person_id: "a",
            display_name: "甲",
            department_id: "front",
            job_role: "engineer",
            version: 1,
            template_version: 2,
            confirmed_by: "hr",
            confirmed_at: "2026-11-06T00:00:00Z",
            employment_start: "2026-11-05",
            employment_end: "2026-12-31",
            permission: "read",
            ready: true,
            resources: [{ id: "repo", name: "可信仓库", kind: "repos" }],
            requested_changes: {},
          },
        ],
      };
    if (path.endsWith("/onboarding-batch")) return null;
    if (path.endsWith("/catalog")) return { items: [] };
    if (path.endsWith("/turns")) return { version: 2 };
    return {};
  });
  const w = mount(OnboardingAssistant, {
    props: {
      api,
      conversation: {
        id: "s",
        version: 1,
        submissions: [],
        turns: [{ content: "办理入职", version: 1 }],
      },
    },
  });
  wrappers.push(w);
  return { w, api };
}

it("入职：人员与依据就绪时一键生成办理单，表单收起", async () => {
  const { w, api } = onboarding(["a"]);
  await flushPromises();
  expect(w.text()).toContain("为 甲");
  expect(formOpen(w)).toBe(false);
  await button(w, "按此建议生成办理单")!.trigger("click");
  await flushPromises();
  const proposal = api.mock.calls.find(([p]) => p.endsWith("/proposals"))!;
  expect(
    JSON.parse(String(proposal[1]!.body)).request.target_person_ids,
  ).toEqual(["a"]);
  expect(w.emitted("changed")).toHaveLength(1);
});

it("入职：没有选定人员时在对话里点选", async () => {
  const { w } = onboarding([]);
  await flushPromises();
  expect(w.text()).toContain("为谁办理入职？");
  expect(formOpen(w)).toBe(false);
  await w
    .findAll("button")
    .find((b) => b.text().startsWith("甲"))!
    .trigger("click");
  expect(button(w, "按此建议生成办理单")).toBeDefined();
});

const sid = "00000000-0000-4000-8000-000000000001";
const root = "/v1/assistant/conversations";
function conversation(
  assistantModel: any,
  conversationId: string | undefined = sid,
  // 传入时模拟“查证之后又保存了一轮”：查证已过期，方案是否仍有效由 available 决定。
  staleRun?: { available: boolean },
) {
  const api = vi.fn(async (path: string): Promise<any> => {
    if (path === root)
      return {
        items: [{ id: sid, business_type: "offboarding", version: 1 }],
        ...(assistantModel === undefined
          ? {}
          : { assistant_model: assistantModel }),
      };
    if (path.endsWith("/events")) return { items: [] };
    if (path.includes("/runs/"))
      return {
        status: "stale",
        mode: "model",
        provider: "p",
        model: "m",
        usage: { model_calls: 3, tool_calls: 3 },
        result: null,
      };
    if (path.includes("/proposals/"))
      return {
        revision: 1,
        proposal_digest: "d",
        available: staleRun!.available,
        confirmation_id: null,
        expires_at: "2099-01-01T00:00:00Z",
        request: {},
        preview: {},
        previous_revision: null,
        changed_fields: [],
      };
    return {
      id: sid,
      business_type: "offboarding",
      version: 1,
      expires_at: "2099-01-01T00:00:00Z",
      turns: [{ turn_key: "t", version: 1, content: "办理离职交接" }],
      proposals: staleRun ? [{ revision: 1 }] : [],
      current_revision: staleRun ? 1 : null,
      submissions: [],
      latest_run: staleRun ? { turn_key: "t" } : null,
    };
  });
  const w = mount(Assistant, {
    props: { api, conversationId, capabilities: capabilityFixture() },
  });
  wrappers.push(w);
  return w;
}

it("未配置模型：提示可以使用工作台，表单收起，按钮进入原办理入口", async () => {
  const w = conversation({ available: false, reason: "model_not_enabled" });
  await flushPromises();
  expect(w.text()).toContain("未配置模型");
  expect(w.text()).toContain("可以使用工作台办理");
  expect(formOpen(w)).toBe(false);
  expect(w.find(".assistant-conv .turn.step input").exists()).toBe(false);
  await w.get('[data-testid="assistant-open-draft"]').trigger("click");
  expect(w.find(".assistant-pane input").exists()).toBe(true);
  await button(w, "去工作台办理")!.trigger("click");
  expect(w.emitted("open")).toEqual([["offboarding"]]);
});

it.each([
  ["模型可用", { available: true, reason: null }],
  ["服务端未返回该字段", undefined],
])("%s时不显示未配置提示", async (_name, state) => {
  const w = conversation(state);
  await flushPromises();
  expect(w.text()).not.toContain("未配置模型");
  expect(formOpen(w)).toBe(false);
});

it("未配置模型：新办理页同样提示", async () => {
  const w = conversation(
    { available: false, reason: "model_not_configured" },
    "",
  );
  await flushPromises();
  expect(w.text()).toContain("未配置模型");
  expect(w.get('a[href="#/workspace/home"]').text()).toContain("工作台");
});

it("生成办理单后查证过期：方案仍有效时不再要求重新查证", async () => {
  const w = conversation({ available: true, reason: null }, sid, {
    available: true,
  });
  await flushPromises();
  const text = w.get('[aria-label="查证结果"]').text();
  expect(text).toContain("查证后已生成办理单");
  expect(text).toContain("请在办理单里核对并确认");
  expect(text).not.toContain("重新查证");
  expect(text).not.toContain("需求已更新");
});

it("需求更新使方案失效时仍提示重新查证", async () => {
  const w = conversation({ available: true, reason: null }, sid, {
    available: false,
  });
  await flushPromises();
  const text = w.get('[aria-label="查证结果"]').text();
  expect(text).toContain("需求已更新");
  expect(text).toContain("请对最新轮次重新查证");
});
