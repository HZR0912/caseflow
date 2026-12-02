import { mount, flushPromises } from "@vue/test-utils";
import { expect, it, vi } from "vitest";
import Assistant from "../src/AssistantConversation.vue";
import OnboardingAssistant from "../src/OnboardingAssistant.vue";
import ProcurementAssistant from "../src/ProcurementAssistant.vue";
import { ApiError } from "../src/session";
import { capabilityFixture, employeeBusinesses } from "./capability-fixture";

const root = "/v1/assistant/conversations";
const routing = "/v1/assistant/routing";
const procurementIntake = "/v1/assistant/procurement-intake";
const policySearch = "/v1/policies/search";
const sid = "00000000-0000-4000-8000-000000000001";
const text = "想给团队配监控";
const businessResult = { kind: "business", business: "procurement", can_start: true, mode: "rules" };
const policyResult = { kind: "policy", mode: "test_model" };
const policyQuestion = "差旅住宿报销标准是什么？";
const excerpt = {
  chunk_id: "travel-expense@2026.1#001",
  version: "2026.1",
  citation: "差旅报销制度 · 住宿费（2026.1）",
  quote: "住宿费在规定限额内凭票报销。",
  char_start: 10,
  char_end: 24,
};
function fixture(result: any = businessResult, available: boolean | null = true, fail = "", search?: () => Promise<{ items: typeof excerpt[] }>) {
  let failures = 0;
  const api = vi.fn(async (path: string, init?: RequestInit) => {
    if (!init?.method) return { items: [], ...(available === null ? {} : { assistant_model: { available } }) };
    if (path === fail && failures++ === 0) throw new Error("网络连接失败");
    if (path === procurementIntake) return result;
    if (path === routing) return result;
    if (path === policySearch && search) return search();
    if (path === root) return { id: sid, version: 0 };
    if (path.endsWith("/turns")) return { version: 1 };
    if (path.endsWith("/runs")) return { status: "completed" };
    throw new Error("unexpected write " + path);
  });
  const w = mount(Assistant, { props: { api, capabilities: capabilityFixture({ businesses: employeeBusinesses }) } });
  return { api, w };
}
function button(w: any, label: string) {
  return w.findAll("button").find((b: any) => b.text() === label)!;
}
async function input(w: any, value = text) {
  await flushPromises();
  await w.get('[aria-label="直接说要办的事"]').setValue(value);
}

it("routes, creates, saves and investigates a non-procurement conversation in order", async () => {
  const { api, w } = fixture({
    intent: "other_business",
    status: "not_handled",
    action: "route_business",
    routing: { kind: "business", business: "offboarding", can_start: true },
  });
  await input(w);
  await w.get("form").trigger("submit");
  await flushPromises();
  expect(w.emitted("select")).toBeUndefined();
  expect(w.text()).toContain("这是离职交接的事");
  await button(w, "开始办理离职交接").trigger("click");
  await flushPromises();
  const writes = api.mock.calls.filter(([, i]) => i?.method === "POST");
  expect(writes.map(([p]) => p)).toEqual([procurementIntake, root, `${root}/${sid}/turns`, `${root}/${sid}/runs`]);
  expect(JSON.parse(String(writes[0][1]?.body))).toEqual({ content: text, context: [], unified: true });
  expect(JSON.parse(String(writes[2][1]?.body))).toMatchObject({ content: text, expected_version: 0 });
  const turn = JSON.parse(String(writes[2][1]?.body));
  expect(JSON.parse(String(writes[3][1]?.body))).toEqual({ turn_key: turn.turn_key, expected_version: 1 });
  expect(w.emitted("select")).toEqual([[sid]]);
  w.unmount();
});

it.each([
  [{intent: 'procurement_start', status: 'clarify', action: 'clarify', ask: {question: '请说明要采购的商品和数量。'}}, '请说明要采购的商品和数量。'],
  [{intent: 'procurement_start', status: 'ready', action: 'start_procurement', requirement: {intent: 'start'}}, '请明确要采购的商品和数量。'],
])('does not silently open a procurement conversation without a product: %j', async (response, intakeQuestion) => {
  const api = vi.fn(async (path: string, init?: RequestInit) => {
    if (!init?.method) return {items: [], assistant_model: {available: true}};
    if (path === procurementIntake) return response;
    throw Error('unexpected write ' + path);
  });
  const w = mount(Assistant, {props: {api, capabilities: capabilityFixture({businesses: employeeBusinesses})}});
  try {
    await input(w);
    await w.get('form').trigger('submit');
    await flushPromises();
    const writes = api.mock.calls.filter(([, init]) => init?.method === 'POST');
    expect(writes.map(([path]) => path)).toEqual([procurementIntake]);
    expect(JSON.parse(String(writes[0][1]?.body))).toEqual({content: text, context: [], unified: true});
    expect(w.text()).toContain(intakeQuestion);
    expect(w.emitted('select')).toBeUndefined();
  } finally { w.unmount(); }
});

it.each([
  [{ intent: "out_of_scope", status: "not_handled", action: "reply", reply: "助手办理入职、采购、离职、转岗四类事项，这件事不在其中。" }, "助手办理入职、采购、离职、转岗四类事项，这件事不在其中。", null],
  [{ intent: "chitchat", status: "not_handled", action: "reply", reply: "没认出要办哪件事，可以直接选下面的业务。" }, "没认出要办哪件事，可以直接选下面的业务。", null],
  [{ intent: "other_business", status: "not_handled", action: "route_business", routing: { kind: "business", business: "procurement", can_start: false } }, "这是软件采购的事，当前身份无权办理。", null],
  [{ intent: "other_business", status: "not_handled", action: "route_business", routing: { kind: "elsewhere", target: "refund" } }, "退款在采购工作区办理：打开原采购申请，使用退款表单。", "refund"],
  [{ intent: "other_business", status: "not_handled", action: "route_business", routing: { kind: "elsewhere", target: "cancel" } }, "取消在原申请详情里办理。", "cancel"],
])("shows the unified entry result without creating a conversation: %j", async (result, expected, target) => {
  const { api, w } = fixture(result);
  await input(w);
  await w.get("form").trigger("submit");
  await flushPromises();
  expect(w.get("article.turn.me .say").text()).toBe(text);
  expect(w.get("article.turn:not(.me) .say").text()).toContain(expected);
  expect(api.mock.calls.filter(([, i]) => i?.method).map(([p]) => p)).toEqual([procurementIntake]);
  expect(w.emitted("select")).toBeUndefined();
  if (target) expect(w.find(`a[href="#/workspace/${target === "refund" ? "procurement" : "requests"}"]`).exists()).toBe(true);
  w.unmount();
});

it("looks up a policy question and shows the original excerpt and citation without creating a conversation", async () => {
  const { api, w } = fixture({
    intent: "policy_inquiry",
    status: "not_handled",
    action: "inquiry",
    inquiry: { topic: "policy", status: "found", next_action: "none", items: [excerpt] },
  });
  const original = `  ${policyQuestion}  `;
  await input(w, original);
  await w.get("form").trigger("submit");
  await flushPromises();
  const posts = api.mock.calls.filter(([, i]) => i?.method === "POST");
  expect(posts.map(([path]) => path)).toEqual([procurementIntake]);
  expect(JSON.parse(String(posts[0][1]?.body))).toEqual({ content: original, context: [], unified: true });
  expect(w.get("blockquote").text()).toContain(excerpt.quote);
  expect(w.get("blockquote").text()).toContain(excerpt.citation);
  expect(w.get("blockquote button").text()).toContain("查看原文段落");
  expect(w.text()).not.toContain("助手目前不解答");
  expect(w.emitted("select")).toBeUndefined();
  w.unmount();
});

it.each([
  ["empty", "没有检索到相关的制度原文。"],
  ["denied", "当前身份没有查询权限。"],
  ["unavailable", "查询服务暂不可用，尚未取得结果。"],
] as const)("distinguishes the policy inquiry outcome: %s", async (status, expected) => {
  const { w } = fixture({
    intent: "policy_inquiry",
    status: "not_handled",
    action: "inquiry",
    inquiry: { topic: "policy", status, next_action: "none" },
  });
  await input(w, policyQuestion);
  await w.get("form").trigger("submit");
  await flushPromises();
  expect(w.text()).toContain(expected);
  expect(w.find("blockquote").exists()).toBe(false);
  expect(w.emitted("select")).toBeUndefined();
  w.unmount();
});

it("accepts 200 Unicode code points and rejects 201 without calling policy search or showing the old excerpt", async () => {
  const { api, w } = fixture(policyResult, null, "", async () => ({ items: [excerpt] }));
  const limit = "规".repeat(199) + "𠮷";
  await input(w, limit);
  await w.get("form").trigger("submit");
  await flushPromises();
  expect(w.get("blockquote").text()).toContain(excerpt.quote);
  const tooLong = limit + "？";
  await input(w, tooLong);
  expect(w.find("blockquote").exists()).toBe(false);
  await w.get("form").trigger("submit");
  await flushPromises();
  expect(w.text()).toContain("制度问题最多 200 字，请缩短后重试。");
  expect(w.find("blockquote").exists()).toBe(false);
  expect(w.get("textarea").element.value).toBe(tooLong);
  expect(api.mock.calls.filter(([path]) => path === policySearch)).toHaveLength(1);
  w.unmount();
});

it("clears the prior policy result during a failed retry even when the input has not changed", async () => {
  let rejectRetry!: (reason: Error) => void;
  const retry = new Promise<never>((_, reject) => { rejectRetry = reject; });
  const search = vi.fn(async () => ({ items: [excerpt] })).mockImplementationOnce(async () => ({ items: [excerpt] })).mockImplementationOnce(() => retry);
  const { w } = fixture(policyResult, null, "", search);
  await input(w, policyQuestion);
  await w.get("form").trigger("submit");
  await flushPromises();
  expect(w.get("blockquote").text()).toContain(excerpt.quote);
  await w.get("form").trigger("submit");
  await flushPromises();
  expect(w.find("blockquote").exists()).toBe(false);
  rejectRetry(new Error("网络连接失败，请检查网络后重试。"));
  await flushPromises();
  expect(w.text()).toContain("制度检索失败，请稍后重试。");
  expect(w.find("blockquote").exists()).toBe(false);
  w.unmount();
});

it("does not show a delayed policy result after leaving and returning to the start page", async () => {
  let finish!: (result: any) => void;
  const api = vi.fn(async (path: string, init?: RequestInit) => {
    if (!init?.method) return { items: [], assistant_model: { available: true } };
    if (path === procurementIntake) {
      return new Promise((resolve) => { finish = resolve; });
    }
    throw new Error("unexpected write " + path);
  });
  const w = mount(Assistant, { props: { api, capabilities: capabilityFixture({ businesses: employeeBusinesses }) } });
  await input(w, policyQuestion);
  await w.get("form").trigger("submit");
  await flushPromises();
  await w.setProps({ conversationId: sid });
  await w.setProps({ conversationId: undefined });
  finish({
    intent: "policy_inquiry",
    status: "not_handled",
    action: "inquiry",
    inquiry: { topic: "policy", status: "found", next_action: "none", items: [excerpt] },
  });
  await flushPromises();
  expect(w.find("blockquote").exists()).toBe(false);
  w.unmount();
});

it("asks before creating either of two businesses in unified routing", async () => {
  const { api, w } = fixture({
    intent: "other_business",
    status: "not_handled",
    action: "route_business",
    routing: {
      kind: "business",
      business: "offboarding",
      second: "onboarding",
      can_start: true,
      can_start_second: true,
    },
  });
  const original = "张三现在离职，同时给李四办入职";
  await input(w, original);
  await w.get("form").trigger("submit");
  await flushPromises();
  expect(w.text()).toContain("先办哪件？");
  expect(api.mock.calls.filter(([, i]) => i?.method)).toHaveLength(1);
  await button(w, "开始办理离职交接").trigger("click");
  await flushPromises();
  const writes = api.mock.calls.filter(([, i]) => i?.method === "POST");
  expect(writes.map(([p]) => p)).toEqual([procurementIntake, root, `${root}/${sid}/turns`, `${root}/${sid}/runs`]);
  expect(JSON.parse(String(writes[1][1]?.body))).toEqual({ business_type: "offboarding" });
  expect(JSON.parse(String(writes[2][1]?.body))).toMatchObject({ content: original });
  expect(w.emitted("select")).toEqual([[sid]]);
  w.unmount();
});

it("asks for the chosen matter without creating or investigating an inseparable sentence", async () => {
  const { api, w } = fixture({ kind: "ambiguous", candidates: ["offboarding", "onboarding"], can_scope_choice: false }, null);
  const original = "张三离职，同时给他办入职";
  await input(w, original);
  await w.get("form").trigger("submit");
  await flushPromises();
  await button(w, "离职交接").trigger("click");
  await flushPromises();
  expect(w.text()).toContain("请单独说明离职交接要办的事项和涉及人员");
  expect(w.get("textarea").element.value).toBe(original);
  expect(api.mock.calls.filter(([, i]) => i?.method).map(([p]) => p)).toEqual([routing]);
  expect(w.emitted("select")).toBeUndefined();
  await input(w, "张三现在离职");
  expect(w.text()).not.toContain("先办哪件？");
  expect(w.text()).not.toContain("请单独说明");
  w.unmount();
});

it.each([
  ["procurement", ProcurementAssistant, "为张三采购1席持续集成用于验收"],
  ["onboarding", OnboardingAssistant, "为李四办入职"],
] as const)("reload keeps the original in the timeline and only the chosen text in %s", async (business, sheet, selected) => {
  const foreign = "2027-03-01 为王五办离职并回收5席设计工具";
  const original = foreign + "；" + selected;
  const api = vi.fn(async (path: string, _init?: RequestInit) => {
    if (path === root) return { items: [], assistant_model: { available: true } };
    if (path === `${root}/${sid}`) return {
      id: sid, business_type: business, version: 1, current_revision: null,
      turns: [{ turn_key: "t1", version: 1, content: original, selected_content: selected }],
      submissions: [], proposals: [], latest_run: { turn_key: "t1" },
    };
    if (path.endsWith("/runs/t1")) return {
      status: "waiting", source_version: 1, turn_key: "t1", mode: "structured",
      reason: "model_or_tool_unavailable", usage: { model_calls: 0, tool_calls: 0 },
    };
    return { items: [] };
  });
  const open = () => mount(Assistant, {
    props: { api, conversationId: sid, capabilities: capabilityFixture({ businesses: employeeBusinesses }) },
    global: { stubs: { ProcurementAssistant: true, OnboardingAssistant: true } },
  });
  for (let load = 0; load < 2; load++) {
    const w = open();
    try {
      await flushPromises();
      expect(w.get(".turn.me .say p").text()).toBe(original);
      const child = w.getComponent(sheet);
      expect(child.props("conversation").turns[0].content).toBe(selected);
      if (business === "procurement") expect(child.props("runFailed")).toBe(true);
    } finally {
      w.unmount();
    }
  }
  expect(api.mock.calls.filter(([path]) => path === `${root}/${sid}`)).toHaveLength(2);
  expect(api.mock.calls.every(([, init]) => !init?.method)).toBe(true);
});

it("hides direct input when model unavailable and keeps empty manual creation unchanged", async () => {
  const { api, w } = fixture(businessResult, false);
  await flushPromises();
  expect(w.find('[aria-label="直接说要办的事"]').exists()).toBe(false);
  await button(w, "新建办理会话").trigger("click");
  await flushPromises();
  expect(api.mock.calls.filter(([, i]) => i?.method).map(([p]) => p)).toEqual([root]);
  expect(w.emitted("select")).toEqual([[sid]]);
  w.unmount();
});

it("manual selection with input saves and investigates without routing", async () => {
  const { api, w } = fixture();
  await input(w);
  await button(w, "新建办理会话").trigger("click");
  await flushPromises();
  expect(api.mock.calls.filter(([, i]) => i?.method).map(([p]) => p)).toEqual([root, `${root}/${sid}/turns`, `${root}/${sid}/runs`]);
  w.unmount();
});

it.each([`${root}/${sid}/turns`, `${root}/${sid}/runs`])("opens the created conversation after a later failure: %s", async (fail) => {
  const { w } = fixture({
    intent: "other_business",
    status: "not_handled",
    action: "route_business",
    routing: { kind: "business", business: "offboarding", can_start: true },
  }, true, fail);
  await input(w);
  await w.get("form").trigger("submit");
  await flushPromises();
  await button(w, "开始办理离职交接").trigger("click");
  await flushPromises();
  expect(w.emitted("select")).toEqual([[sid]]);
  w.unmount();
});

it("reuses creation keys after lost responses", async () => {
  const { api, w } = fixture({
    intent: "other_business",
    status: "not_handled",
    action: "route_business",
    routing: { kind: "business", business: "offboarding", can_start: true },
  }, true, root);
  await input(w);
  await w.get("form").trigger("submit");
  await flushPromises();
  await button(w, "开始办理离职交接").trigger("click");
  await flushPromises();
  await button(w, "开始办理离职交接").trigger("click");
  await flushPromises();
  const writes = api.mock.calls.filter(([p, i]) => p === root && i?.method);
  expect(writes).toHaveLength(2);
  expect(writes[0][1]?.headers).toEqual(writes[1][1]?.headers);
  w.unmount();
});
