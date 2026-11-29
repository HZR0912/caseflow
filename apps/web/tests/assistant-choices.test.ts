import { mount, flushPromises } from "@vue/test-utils";
import { afterEach, expect, it, vi } from "vitest";
import Assistant from "../src/AssistantConversation.vue";
import Procurement from "../src/ProcurementAssistant.vue";
import { capabilityFixture, employeeBusinesses } from "./capability-fixture";

const wrappers: Array<ReturnType<typeof mount>> = [];
afterEach(() => { while (wrappers.length) wrappers.pop()!.unmount(); });
const button = (w: any, text: string) => w.findAll("button").find((b: any) => b.text() === text);
const ask = (type: string, options: any[]) => ({question: "请补充" + type, type, options});
const explanation = (ask: any, self_reference = false) => ({kind: "selection_required", headline: "还需补充信息。", facts: [], next: "", ask, self_reference});
const people = [{id: "emp", display_name: "张三", department_id: "研发"}, {id: "peer", display_name: "李四", department_id: "研发"}];
function procurement(type: string, extra: any = {}) {
  const options: Record<string, any[]> = {
    item: [{value: "design", label: "设计席位（¥99.00）"}],
    quantity: [{value: 2, label: "2"}],
    person: people.map(p => ({value: p.id, label: p.display_name})),
  };
  const api = vi.fn(async (_path: string, _init?: RequestInit) => ({self_id: "emp", people, catalog: [{item_id: "ci", name: "构建席位"}, {item_id: "design", name: "设计席位"}], licenses: [], requests: []}));
  const w = mount(Procurement, {props: {api, conversation: {id: "s", version: 1, turns: [{content: "为我采购", version: 1}], submissions: []}, modelSelection: {item_ids: ["ci"], quantity: 1, assignee_ids: [], purpose: "研发构建"}, explanation: explanation(ask(type, options[type])), ...extra}});
  wrappers.push(w); return {w, api};
}

it.each(["item", "quantity", "person"])("%s click changes only the local draft and the impending sentence", async type => {
  const {w, api} = procurement(type); await flushPromises();
  expect(w.text().split("请补充" + type)).toHaveLength(2);
  const label = {item: "设计席位（¥99.00）", quantity: "2", person: "李四"}[type]!;
  await button(w, label).trigger("click"); await flushPromises();
  const sentence = w.get('[data-testid="procurement-sentence"]').text();
  expect(sentence).toContain({item: "设计席位", quantity: "2 席", person: "李四"}[type]);
  expect(sentence).toContain("研发构建");
  if (type === "item") expect((w.get('select[aria-label="选择商品"]').element as HTMLSelectElement).value).toBe("design");
  if (type === "quantity") expect((w.get('input[type="number"]').element as HTMLInputElement).value).toBe("2");
  if (type === "person") expect(Array.from((w.get('select[aria-label="确认使用人"]').element as HTMLSelectElement).selectedOptions).map(o => o.value)).toEqual(["peer"]);
  expect(api.mock.calls).toHaveLength(1);
  expect(api.mock.calls.every(([, init]) => !init?.method)).toBe(true);
});

it('preselects "为我" and lets the user choose another person without saving', async () => {
  const {w, api} = procurement("person", {explanation: explanation(ask("person", people.map(p => ({value:p.id,label:p.display_name}))), true)});
  await flushPromises();
  expect(w.text()).toContain('使用人按"为我"认定为 张三，可以改');
  expect(w.get('[data-testid="procurement-sentence"]').text()).toContain("张三");
  await button(w, "李四").trigger("click");
  expect(w.get('[data-testid="procurement-sentence"]').text()).toContain("李四");
  expect(w.text()).not.toContain('使用人按"为我"认定为 张三，可以改');
  expect(api.mock.calls).toHaveLength(1);
});

it('does not preselect self for multiple seats or override an existing selection', async () => {
  for (const selection of [{quantity: 2, assignee_ids: []}, {quantity: 1, assignee_ids: ["peer"]}]) {
    const {w} = procurement("person", {explanation: explanation(null, true), modelSelection: {item_ids:["ci"],purpose:"研发",...selection}});
    await flushPromises();
    expect(w.text()).not.toContain('使用人按"为我"认定');
  }
});

it('an item choice fills the missing line and preserves an already chosen item', async () => {
  const {w,api}=procurement("item", {modelSelection:{item_ids:["ci",""],quantity:1,assignee_ids:["emp"],purpose:"研发"}});
  await flushPromises();
  await button(w,"设计席位（¥99.00）").trigger("click");
  expect(w.findAll('select[aria-label="选择商品"]').map(s=>(s.element as HTMLSelectElement).value)).toEqual(["ci","design"]);
  expect(api.mock.calls.every(([,init])=>!init?.method)).toBe(true);
});

it('a repeated item choice cannot replace a filled procurement line or send a write', async () => {
  const {w, api} = procurement("item", {modelSelection: {item_ids: ["ci", ""], quantity: 1, assignee_ids: ["emp"], purpose: "研发"}});
  await flushPromises();
  const choice = w.get('[data-ask-type="item"] button');
  // Deliver both clicks before Vue removes the resolved prompt from the DOM.
  await Promise.all([choice.trigger("click"), choice.trigger("click")]);
  expect(api.mock.calls).toEqual([["/v1/assistant/conversations/s/procurement-options"]]);
  expect(w.findAll('select[aria-label="选择商品"]').map(s => (s.element as HTMLSelectElement).value)).toEqual(["ci", "design"]);
  expect(w.find('[data-ask-type="item"]').exists()).toBe(false);
});

function conversation(choice: any, business = "offboarding", legacy = false) {
  const api = vi.fn(async (path: string, init?: RequestInit): Promise<any> => {
    if (init?.method === "POST") {
      if (path === "/v1/assistant/conversations") return {id:"new-session",version:0};
      if (path.endsWith("/turns")) return {version:1};
      return {};
    }
    if (path === "/v1/assistant/conversations") return {items:[]};
    if (path.endsWith("/events")) return {items:[]};
    if (path.includes("/runs/")) return {turn_key:"original",status:"completed",mode:"test_model",usage:{model_calls:1,tool_calls:1},result:{explanation:legacy ? undefined : explanation(choice),observations:[],decision:{choices:[{person_id:"emp",display_name:"张三",department_id:"研发"}]}}};
    return {id:"s",business_type:business,version:2,turns:[{turn_key:"original",version:1,content:"给同事办理调岗",business_clarification:{business:"role_change"}},{turn_key:"later",version:2,content:"随后另存的话"}],submissions:[],proposals:[],latest_run:{turn_key:"original"}};
  });
  const w = mount(Assistant, {props:{api,conversationId:"s",capabilities:capabilityFixture({businesses:employeeBusinesses})}});
  wrappers.push(w); return {w,api};
}

it.each([
  ["date", "2026-11-14", "明天（11 月 14 日）", "生效时间 2026-11-14"],
  ["template", "工程师", "工程师", "目标岗位 工程师"],
  ["person", "emp", "张三（研发 / emp）", "目标人员 张三（研发 / emp）"],
])('%s click fills original run text in input without writes', async (type,value,label,suffix) => {
  const {w,api} = conversation(ask(type,[{value,label}])); await flushPromises();
  await button(w,label).trigger("click"); await flushPromises();
  expect((w.get('#assistant-input').element as HTMLTextAreaElement).value).toBe("给同事办理调岗，"+suffix);
  expect(api.mock.calls.every(([,init])=>!init?.method)).toBe(true);
  expect(w.text()).toContain("业务目标已变化或存在冲突");
  expect(w.text()).not.toContain("选择 张三");
});

it('business suggestion reuses create-save-run-navigate in order and leaves the old session alone', async () => {
  const {w,api} = conversation(ask("business",[{value:"role_change",label:"转岗与临时权限"}])); await flushPromises();
  await button(w,"按这句话新开转岗与临时权限办理").trigger("click"); await flushPromises();
  const writes=api.mock.calls.filter(([,init])=>init?.method);
  expect(writes.map(([path])=>path)).toEqual(["/v1/assistant/conversations","/v1/assistant/conversations/new-session/turns","/v1/assistant/conversations/new-session/runs"]);
  expect(JSON.parse(String(writes[0][1]!.body))).toEqual({business_type:"role_change"});
  expect(JSON.parse(String(writes[1][1]!.body)).content).toBe("给同事办理调岗");
  expect(JSON.parse(String(writes[2][1]!.body)).turn_key).toBe(JSON.parse(String(writes[1][1]!.body)).turn_key);
  expect(w.emitted("select")).toEqual([["new-session"]]);
});

it('text asks show a question with no choice buttons', async () => {
  const {w,api}=conversation(ask("text",[])); await flushPromises();
  expect(w.text()).toContain("请补充text");
  expect(w.findAll('[data-testid="explanation-ask"] button')).toHaveLength(0);
  expect(api.mock.calls.every(([,init])=>!init?.method)).toBe(true);
});

it('legacy personnel choice also fills the input without saving a turn', async () => {
  const {w,api}=conversation(null,"offboarding",true); await flushPromises();
  await w.findAll("button").find(b=>b.text().startsWith("选择 张三"))!.trigger("click");
  await flushPromises();
  expect((w.get('#assistant-input').element as HTMLTextAreaElement).value).toBe("给同事办理调岗，目标人员 张三（研发 / emp）");
  expect(api.mock.calls.every(([,init])=>!init?.method)).toBe(true);
});

