import { mount, flushPromises } from "@vue/test-utils";
import { afterEach, expect, it, vi } from "vitest";
import AssistantConversation from "../src/AssistantConversation.vue";
import ProcurementAssistant from "../src/ProcurementAssistant.vue";
import { capabilityFixture, employeeBusinesses } from "./capability-fixture";

const root = "/v1/assistant/conversations";
const sid = "00000000-0000-4000-8000-000000000001";
const failure = "这一轮没有得到可用建议";
const waiting = "发送需求并查证后，这里会给出采购建议";
const wrappers: Array<ReturnType<typeof mount>> = [];
afterEach(() => {
  while (wrappers.length) wrappers.pop()!.unmount();
});

async function openConversation(run: object, version = 1, proposalAvailable?: boolean) {
  const api = vi.fn(async (path: string, _init?: RequestInit): Promise<any> => {
    if (path === root || path.endsWith("/events") || path.endsWith("/unfinished"))
      return { items: [] };
    if (path.endsWith("/runs/t"))
      return {
        turn_key: "t", source_version: 1, status: "waiting", mode: "test_model",
        usage: { model_calls: 1, tool_calls: 0 }, result: null, reason: null, ...run,
      };
    if (path.endsWith("/procurement-options"))
      return {
        people: [{ id: "emp", display_name: "员工", department_id: "front" }],
        catalog: [{ item_id: "ci", name: "构建席位", vendor: "Corp" }],
        licenses: [], requests: [],
      };
    if (path.endsWith("/proposals/1"))
      return {
        revision: 1, available: proposalAvailable, preview: {}, request: {},
        expires_at: "2099-01-01T00:00:00Z", changed_fields: [],
      };
    if (path === `${root}/${sid}`)
      return {
        id: sid, business_type: "procurement", version, latest_run: { turn_key: "t" },
        turns: [
          { turn_key: "t", version: 1, content: "要一个工具" },
          ...(version > 1 ? [{ turn_key: "t2", version, content: "补充说明" }] : []),
        ],
        submissions: [], proposals: proposalAvailable === undefined ? [] : [{ revision: 1 }],
        current_revision: proposalAvailable === undefined ? null : 1,
      };
    throw new Error(`Unexpected API request: ${path}`);
  });
  const w = mount(AssistantConversation, {
    props: { api, conversationId: sid, capabilities: capabilityFixture({ businesses: employeeBusinesses }) },
  });
  wrappers.push(w);
  await flushPromises();
  const procurement = w.getComponent(ProcurementAssistant);
  return { w, procurement, api };
}

it.each([
  ["已完成但无决定", { status: "completed", result: { reason: "model_protocol_invalid", decision: null } }],
  ["未完成但有决定", { result: { reason: "model_protocol_invalid", decision: { questions: [] } } }],
  ["只有顶层原因", { reason: "run_interrupted_start_new_turn" }],
])("当前查证 %s 时显示失败兜底", async (_label, run) => {
  const { w, procurement } = await openConversation(run);
  expect(procurement.props("runFailed")).toBe(true);
  expect(w.find('.assistant-pane .draft-fields').exists()).toBe(true);
  expect(procurement.text()).toContain(failure);
  expect(procurement.text()).not.toContain(waiting);
});

const itemAsk = { type: "item", question: "请选择商品", options: [{ value: "ci", label: "构建席位（¥55.00）" }] };

it.each([true, false])("保留优先选项，只有失败时自动展开表单（failed=%s）", async (failed) => {
  const { w, procurement, api } = await openConversation({
    status: failed ? "waiting" : "completed",
    result: { reason: failed ? "model_or_tool_unavailable" : null, decision: null, explanation: { ask: itemAsk } },
  });
  expect(procurement.props("runFailed")).toBe(failed);
  const choice = procurement.get('[data-ask-type="item"] button');
  expect(choice.text()).toBe("构建席位（¥55.00）");
  expect(procurement.text().includes(failure)).toBe(failed);
  expect(w.find('.assistant-pane .draft-fields').exists()).toBe(failed);
  await choice.trigger("click");
  const form = w.get('.assistant-pane .draft-fields');
  expect(form.get<HTMLSelectElement>('select[aria-label="选择商品"]').element.value).toBe("ci");
  if (failed) {
    const purpose = form.get<HTMLInputElement>("input");
    await purpose.setValue("编译验证");
    expect(procurement.get('[data-testid="procurement-sentence"]').text()).toContain("编译验证");
  }
  expect(api.mock.calls.every(([, init]) => !init?.method)).toBe(true);
});

it.each([
  ["没有原因", {}],
  ["有决定且已完成", { status: "completed", result: { reason: "model_protocol_invalid", decision: { questions: [] } } }],
])("当前查证 %s 时不触发失败兜底", async (_label, run) => {
  const { w, procurement } = await openConversation(run);
  expect(procurement.props("runFailed")).toBe(false);
  expect(w.find('.assistant-pane .draft-fields').exists()).toBe(false);
  expect(procurement.text()).not.toContain(failure);
});

it.each([true, false])("带顶层原因的旧查证保持原方案语义（available=%s）", async (available) => {
  const { w, procurement, form } = await openConversation({
    status: "stale", reason: "run_interrupted_start_new_turn",
  }, 2, available);
  expect(procurement.props("runFailed")).toBe(false);
  expect(w.find('.assistant-pane .draft-fields').exists()).toBe(false);
  expect(procurement.text()).not.toContain(failure);
  const status = w.get('[aria-label="查证结果"]').text();
  if (available) {
    expect(status).toContain("请在办理单里核对并确认");
    expect(status).not.toContain("重新查证");
  } else {
    expect(status).toContain("请对最新轮次重新查证");
  }
});
