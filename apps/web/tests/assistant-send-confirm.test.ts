// r5 助手页的合并操作：发送并查证、确认并提交、默认业务、侧栏挂载。
import { mount, flushPromises } from "@vue/test-utils";
import { afterEach, expect, it, vi } from "vitest";
import Assistant from "../src/AssistantConversation.vue";
import { capabilityFixture, employeeBusinesses } from "./capability-fixture";

const sid = "00000000-0000-4000-8000-000000000001";
const root = "/v1/assistant/conversations";
const base = root + "/" + sid;
let wrapper: ReturnType<typeof mount> | undefined;
afterEach(() => {
  wrapper?.unmount();
  wrapper = undefined;
  document.body.innerHTML = "";
});

type Options = {
  procurement?: boolean;
  procurementReply?: string;
  keepRevision?: boolean;
  failReadAfterTurn?: boolean;
  proposal?: boolean;
  failRunsOnce?: boolean;
  failSubmissionsOnce?: boolean;
  revisionConflict?: string;
};
function fixture(options: Options = {}) {
  let version = 0;
  const turns: any[] = [];
  let run: any = null;
  let confirmation: string | null = null;
  let currentRevision = options.proposal ? 1 : null;
  let submitted = false;
  let failRuns = !!options.failRunsOnce;
  let failSubmissions = !!options.failSubmissionsOnce;
  const api = vi.fn(async (path: string, init?: RequestInit) => {
    if (init?.method === "POST") {
      const body = JSON.parse(String(init.body));
      if (path === root) return { id: sid, business_type: body.business_type };
      if (path.endsWith("/turns")) {
        version++;
        const reply = options.procurementReply ? { procurement_reply: options.procurementReply } : {};
        turns.push({ ...body, version, ...reply });
        if (options.procurement && !options.keepRevision) currentRevision = null;
        return { turn_key: body.turn_key, version, ...reply };
      }
      if (path.endsWith("/runs")) {
        if (failRuns) {
          failRuns = false;
          throw new Error("网络连接失败");
        }
        run = { turn_key: body.turn_key };
        return {};
      }
      if (path.endsWith("/confirmations")) {
        confirmation = "confirmation-1";
        return { confirmation_id: confirmation, revision: body.revision };
      }
      if (path.endsWith("/submissions")) {
        if (options.revisionConflict) throw Object.assign(new Error("提交冲突"), {status: 409, code: options.revisionConflict});
        if (failSubmissions) {
          failSubmissions = false;
          throw new Error("网络连接失败");
        }
        submitted = true;
        return { request_ref: { kind: "personnel", id: "request-1" } };
      }
    }
    if (path === root)
      return { items: [{ id: sid, business_type: "offboarding", version }] };
    if (path.endsWith("/procurement-options")) return {catalog: [], people: [], licenses: [], requests: []};
    if (path.endsWith("/events")) return { items: [] };
    if (path.includes("/runs/"))
      return {
        status: "waiting",
        mode: "structured",
        provider: "unconfigured",
        model: "unconfigured",
        usage: { model_calls: 0, tool_calls: 0 },
        result: { reason: "model_budget_not_authorized", observations: [] },
      };
    if (path.includes("/proposals/"))
      return {
        revision: Number(path.split('/').at(-1)),
        proposal_digest: "digest-1",
        available: !submitted,
        confirmation_id: confirmation,
        expires_at: "2099-01-01T00:00:00Z",
        request: options.revisionConflict ? {business_type: "procurement", revision_of: "parent", lines: [{item_id: "ci-seat", quantity: 4}]} : {},
        preview: {},
        previous_revision: null,
        changed_fields: [],
      };
    if (path.includes("/followup/")) throw new Error("followup not in scope");
    if (path === base && options.failReadAfterTurn && version > 0) throw Error('重读失败');
    return {
      id: sid,
      business_type: options.procurement ? "procurement" : "offboarding",
      version,
      expires_at: "2099-01-01T00:00:00Z",
      turns: [...turns],
      proposals: options.proposal ? [{ revision: 1 }, ...(options.procurement ? [{revision: 2}] : [])] : [],
      current_revision: currentRevision,
      latest_run: run,
      submissions: submitted
        ? [
            {
              business_key: "confirmation-1",
              proposal_digest: "digest-1",
              request_ref: { kind: "personnel", id: "request-1" },
            },
          ]
        : [],
    };
  });
  const posts = (suffix: string) =>
    api.mock.calls.filter(
      ([path, init]) => init?.method === "POST" && path.endsWith(suffix),
    );
  return { api, posts };
}
function open(f: ReturnType<typeof fixture>) {
  wrapper = mount(Assistant, {
    props: {
      api: f.api,
      conversationId: sid,
      capabilities: capabilityFixture(),
    },
  });
  return wrapper;
}
function button(w: any, label: string) {
  return w.findAll("button").find((b: any) => b.text() === label);
}

it("发送并查证：一次点击先保存再查证同一轮，不重复保存", async () => {
  const f = fixture();
  const w = open(f);
  await flushPromises();
  await w.get("textarea").setValue("为我准备一席持续集成工具");
  await w.get("form").trigger("submit");
  await flushPromises();
  const writes = f.api.mock.calls
    .filter(([, init]) => init?.method === "POST")
    .map(([path]) => path);
  expect(writes).toEqual([base + "/turns", base + "/runs"]);
  const turn = JSON.parse(String(f.posts("/turns")[0][1]!.body));
  expect(JSON.parse(String(f.posts("/runs")[0][1]!.body))).toEqual({
    turn_key: turn.turn_key,
    expected_version: 1,
  });
  expect(button(w, "发送并查证")!.attributes("type")).toBe("submit");
  expect(w.get('[aria-label="查证结果"]').text()).toContain("结构化办理模式");
});

it("保存成功但查证失败：重新读取后这一轮仍在，可单独查证，不再保存第二次", async () => {
  const f = fixture({ failRunsOnce: true });
  const w = open(f);
  await flushPromises();
  await w.get("textarea").setValue("本轮内容");
  await w.get("form").trigger("submit");
  await flushPromises();
  expect(w.get('[role="alert"]').text()).toContain("网络连接失败");
  await button(w, "重新读取")!.trigger("click");
  await flushPromises();
  expect(w.text()).toContain("本轮内容");
  expect(w.text()).toContain("最新一轮已保存，还没查证");
  await button(w, "查证本轮需求")!.trigger("click");
  await flushPromises();
  expect(f.posts("/turns")).toHaveLength(1);
  expect(f.posts("/runs")).toHaveLength(2);
  const turn = JSON.parse(String(f.posts("/turns")[0][1]!.body));
  expect(JSON.parse(String(f.posts("/runs")[1][1]!.body)).turn_key).toBe(
    turn.turn_key,
  );
});

it("采购轮次直接展示服务端的纯文字回复，不调用查证", async () => {
  const f = fixture({ procurement: true, procurementReply: "这两席用于什么工作？" });
  const w = open(f);
  await flushPromises();
  await w.get("textarea").setValue("我要采购两席");
  await w.get("form").trigger("submit");
  await flushPromises();
  expect(w.get('[aria-label="对话区"]').text()).toContain("这两席用于什么工作？");
  expect(button(w, "查证本轮需求")!.attributes("disabled")).toBeDefined();
  expect(f.posts("/runs")).toHaveLength(0);
});

it.each(["点击", "键入"])("追加商品：%s SKU 走同一版本化轮次，商品行来自服务端读回", async (action) => {
  const initial = { item_id: "ci-seat", quantity: 2, assignee_ids: ["emp", "hr"] };
  const added = { item_id: "design-seat", quantity: 1, assignee_ids: [] };
  const question = "要添加哪款商品？请说商品名或编号。";
  const turns: any[] = [{ turn_key: "append", version: 4, content: "还能加一份其他商品吗？",
    procurement_reply: question, append_item_question: { quantity: 1 } }];
  const lines = [initial];
  let accept!: () => void;
  const pending = new Promise<void>(resolve => { accept = resolve; });
  const api = vi.fn(async (path: string, init?: RequestInit) => {
    const version = turns.at(-1).version;
    if (path === base + "/turns" && init?.method === "POST") {
      const body = JSON.parse(String(init.body));
      await pending;
      lines.push(added);
      const reply = { turn_key: body.turn_key, version: 5, procurement_reply: "还需指定设计席位的使用人。" };
      turns.push({ ...body, ...reply });
      return reply;
    }
    const draft = { purpose: "夜间构建", lines: [...lines] };
    if (path === base) return { id: sid, business_type: "procurement", version, turns: [...turns],
      requirement_state: { intent: "start", ...draft }, proposals: [], submissions: [] };
    if (path === base + "/procurement-workspace") return { version, draft };
    if (path === base + "/procurement-options") return { catalog: [
      { item_id: "ci-seat", name: "持续集成席位" }, { item_id: "design-seat", name: "设计席位" },
    ], people: [{ id: "emp" }, { id: "hr" }], licenses: [], requests: [] };
    if (init?.method === "POST") throw Error("unexpected write " + path);
    return { items: [] };
  });
  const w = wrapper = mount(Assistant, { props: { api, conversationId: sid, capabilities: capabilityFixture() } });
  await flushPromises();
  const picker = w.get('[data-ask-type="item"]');
  expect(picker.text()).toContain(question);
  expect(picker.findAll('button').map(b => b.text())).toEqual(["设计席位"]);
  expect(api.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(0);
  if (action === "点击") await picker.get('button').trigger('click');
  else {
    await w.get('textarea').setValue('design-seat');
    await w.get('form').trigger('submit');
  }
  const posts = api.mock.calls.filter(([, init]) => init?.method === "POST");
  expect(posts.map(([path]) => path)).toEqual([base + "/turns"]);
  expect(JSON.parse(String(posts[0][1]?.body))).toEqual({
    turn_key: expect.any(String), expected_version: 4, content: "design-seat",
  });
  const summary = '[aria-label="已保存采购草稿"]';
  expect(w.get(summary).text()).not.toContain('design-seat');
  expect(w.get('[aria-label="采购方案编辑"]').findAll('fieldset')).toHaveLength(1);
  accept();
  await flushPromises();
  expect(w.get(summary).text()).toContain('ci-seat 2 席；已知接收人 2 人');
  expect(w.get(summary).text()).toContain('design-seat 1 席；已知接收人 0 人');
  expect(w.get('[aria-label="采购方案编辑"]').findAll('fieldset')).toHaveLength(2);
  expect(w.find('[data-ask-type="item"]').exists()).toBe(false);
  expect(api.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(1);
});

it("采购消息保存后查证失败，直接重试同一轮", async () => {
  const f = fixture({ procurement: true, failRunsOnce: true });
  const w = open(f);
  await flushPromises();
  await w.get("textarea").setValue("采购原话");
  await w.get("form").trigger("submit");
  await flushPromises();
  expect(w.get('.conv-turns').text()).toContain("采购原话");
  await button(w, "查证本轮需求")!.trigger("click");
  await flushPromises();
  expect(f.posts("/turns")).toHaveLength(1);
  expect(f.posts("/runs")).toHaveLength(2);
  expect(f.posts("/runs")[1][1]?.body).toBe(f.posts("/runs")[0][1]?.body);
});

it("确认并提交：先确认，再以确认编号为幂等键提交", async () => {
  const f = fixture({ proposal: true });
  const w = open(f);
  await flushPromises();
  expect(button(w, "提交或恢复原确认申请")).toBeUndefined();
  await button(w, "确认并提交")!.trigger("click");
  await flushPromises();
  expect(JSON.parse(String(f.posts("/confirmations")[0][1]!.body))).toMatchObject(
    { revision: 1, proposal_digest: "digest-1", expected_version: 0 },
  );
  const [, init] = f.posts("/submissions")[0];
  expect(JSON.parse(String(init!.body))).toEqual({
    confirmation_id: "confirmation-1",
  });
  expect((init!.headers as any)["Idempotency-Key"]).toBe("confirmation-1");
  expect(w.get('[aria-label="方案区"]').text()).toContain("已提交");
  expect(w.get('[aria-label="活动区"]').text()).toContain("已关联申请");
});

it('采购只在聊天内确认一次当前版本；只读查询保持有效，历史版本不可确认', async () => {
  const f = fixture({procurement: true, proposal: true, procurementReply: '目录价仅供参考。', keepRevision: true});
  const w = open(f);
  await flushPromises();
  await w.get('textarea').setValue('这一席的目录价是多少？');
  await w.get('form').trigger('submit');
  await flushPromises();
  const confirmation = () => w.findAll('button').filter(b => b.text() === '确认并提交版本 1');
  expect(confirmation()).toHaveLength(1);
  expect(w.get('[aria-label="对话区"]').find('[aria-label="采购方案确认"]').exists()).toBe(true);
  expect(w.get('[aria-label="方案区"]').text()).not.toContain('确认并提交');
  await button(w, '查看版本 2')!.trigger('click');
  await flushPromises();
  expect(confirmation()).toHaveLength(0);
  expect(f.posts('/confirmations')).toHaveLength(0);
  await button(w, '查看版本 1')!.trigger('click');
  await flushPromises();
  await confirmation()[0].trigger('click');
  await flushPromises();
  expect(JSON.parse(String(f.posts('/confirmations')[0][1]?.body))).toMatchObject({expected_version: 1, revision: 1});
  expect(JSON.parse(String(f.posts('/submissions')[0][1]?.body))).toEqual({confirmation_id: 'confirmation-1'});
});

it('采购写入取消旧确认，即使重新打开历史版本也不能提交', async () => {
  const f = fixture({procurement: true, proposal: true, procurementReply: '已经更新采购用途。', failSubmissionsOnce: true});
  const w = open(f);
  await flushPromises();
  await button(w, '确认并提交版本 1')!.trigger('click');
  await flushPromises();
  await w.get('textarea').setValue('用途改成构建');
  await w.get('form').trigger('submit');
  await flushPromises();
  await button(w, '查看版本 1')!.trigger('click');
  await flushPromises();
  expect(w.find('[aria-label="采购方案确认"]').exists()).toBe(false);
  expect(w.findAll('button').some(b => /提交或恢复原确认申请|确认并提交/.test(b.text()))).toBe(false);
  expect(f.posts('/submissions')).toHaveLength(1);
});

it('同一采购会话重读后保留侧栏未保存的编辑，并阻止提交先前的方案', async () => {
  const f = fixture({procurement: true, proposal: true});
  const w = open(f);
  await flushPromises();
  await button(w, '修改草稿')!.trigger('click');
  const field = () => w.get<HTMLInputElement>('[aria-label="采购方案编辑"] label input:not([type])');
  await field().setValue('还没保存的用途');
  await button(w, '重新读取')!.trigger('click');
  await flushPromises();
  expect(field().element.value).toBe('还没保存的用途');
  expect(button(w, '确认并提交版本 1')!.attributes('disabled')).toBeDefined();
  expect(f.posts('/confirmations')).toHaveLength(0);
});

it('采购消息已保存但重读失败时，禁止确认尚未核实的先前版本', async () => {
  const f = fixture({procurement: true, proposal: true, procurementReply: '已更新。', failReadAfterTurn: true});
  const w = open(f);
  await flushPromises();
  await w.get('textarea').setValue('用途改成构建');
  await w.get('form').trigger('submit');
  await flushPromises();
  expect(w.get('[role="alert"]').text()).toContain('重读失败');
  expect(button(w, '确认并提交版本 1')!.attributes('disabled')).toBeDefined();
  expect(f.posts('/confirmations')).toHaveLength(0);
});

it.each([
  ["procurement_payment_changed", "原单付款状态已变化"],
  ["procurement_revision_target_exceeds_paid_license", "超过原单已付许可数量"],
])("旧修订方案 %s 拒绝后保留目标，不再次提交", async (code, reason) => {
  const f = fixture({proposal: true, revisionConflict: code});
  const w = open(f);
  await flushPromises();
  await button(w, "确认并提交")!.trigger("click");
  await flushPromises();
  const message = w.get('[role="alert"]').text();
  expect(message).toContain("修订未提交");
  expect(message).toContain(reason);
  expect(message).toContain("4 席");
  expect(f.posts("/submissions")).toHaveLength(1);
  await button(w, "重新读取")!.trigger("click");
  await flushPromises();
  expect(button(w, "提交或恢复原确认申请")!.attributes("disabled")).toBeDefined();
  expect(w.text()).toContain(reason);
});

it("重新读取后仍阻止同一超限修订预演", async () => {
  const turns: any[] = [{version:1, content:"改成 4 席", revision_draft:{parent_id:"parent", item_id:"ci-seat", purpose:"研发", target_quantity:4, payment_proof:"a".repeat(64)}}];
  const people = ["emp", "p2", "p3", "p4"].map(id => ({id}));
  let version = 1;
  const api = vi.fn(async (url: string, init?: RequestInit) => {
    if (url === root) return {items:[{id:sid,business_type:"procurement",version:1}]};
    if (url === base) return {id:sid,business_type:"procurement",version,turns:[...turns],proposals:[],submissions:[{business_key:"old",request_ref:{kind:"approval",id:"parent"}}],requirement_state:{intent:"purchase",item_id:"ci-seat",quantity:3,purpose:"研发"},expires_at:"2099-01-01T00:00:00Z"};
    if (url.endsWith("/procurement-options")) return {people,catalog:[{item_id:"ci-seat",name:"工具席位"}],licenses:[],requests:[]};
    if (url.endsWith("/parent")) return {can_revise:true, snapshot:{procurement:{}}};
    if (url.endsWith("/turns")) { turns.push({...JSON.parse(String(init!.body)),version:++version}); return {version}; }
    if (url.endsWith("/quote")) return {quote:"q",total_cents:22000};
    if (url.endsWith("/proposals")) throw Object.assign(new Error("冲突"),{status:409,code:"procurement_revision_target_exceeds_paid_license"});
    return {items:[]};
  });
  const w = wrapper = mount(Assistant, {props:{api, conversationId:sid, capabilities:capabilityFixture()}});
  await flushPromises();
  await w.get("select[multiple]").setValue(people.map(p => p.id));
  await button(w,"取得报价并预演新方案")!.trigger("click");
  await flushPromises();
  expect(w.text()).toContain("超过原单已付许可数量");
  await button(w,"重新读取")!.trigger("click");
  await flushPromises();
  expect(button(w,"取得报价并预演新方案")!.attributes("disabled")).toBeDefined();
  expect(w.get('input[type="number"]').element).toHaveProperty("value", "4");
  expect(w.text()).toContain("超过原单已付许可数量");
});

it("确认成功但提交失败：重新读取后只补提交，不产生第二次确认", async () => {
  const f = fixture({ proposal: true, failSubmissionsOnce: true });
  const w = open(f);
  await flushPromises();
  await button(w, "确认并提交")!.trigger("click");
  await flushPromises();
  expect(w.get('[role="alert"]').text()).toContain("网络连接失败");
  await button(w, "重新读取")!.trigger("click");
  await flushPromises();
  expect(button(w, "确认并提交")).toBeUndefined();
  expect(w.get('[aria-label="方案区"]').text()).toContain("已确认，尚未提交");
  await button(w, "提交或恢复原确认申请")!.trigger("click");
  await flushPromises();
  expect(f.posts("/confirmations")).toHaveLength(1);
  expect(f.posts("/submissions")).toHaveLength(2);
  expect(
    f.posts("/submissions").map(([, i]) => (i!.headers as any)["Idempotency-Key"]),
  ).toEqual(["confirmation-1", "confirmation-1"]);
});

it("新办理默认选中第一项有资格的业务，无资格项不可选", async () => {
  const api = vi.fn(async (path: string, init?: RequestInit) =>
    init?.method === "POST" ? { id: sid, version: 0 } : { items: [] },
  );
  wrapper = mount(Assistant, {
    props: {
      api,
      capabilities: capabilityFixture({
        businesses: {
          ...employeeBusinesses,
          onboarding: {
            can_start: false,
            can_read_candidates: false,
            scope: "none",
            reason_code: "onboarding_lead_relationship_required",
          },
        },
      }),
    },
  });
  await flushPromises();
  const radio = (id: string) => wrapper!.get(`[data-business="${id}"]`);
  expect(radio("onboarding").attributes("disabled")).toBeDefined();
  expect(radio("procurement").attributes("aria-checked")).toBe("true");
  await radio("role_change").trigger("click");
  await button(wrapper, "新建办理会话")!.trigger("click");
  await flushPromises();
  const [path, init] = api.mock.calls.find(([, i]) => i?.method === "POST")!;
  expect(path).toBe(root);
  expect(JSON.parse(String(init!.body))).toEqual({ business_type: "role_change" });
  expect(wrapper.emitted("select")![0]).toEqual([sid]);
});

it("给出侧栏挂载点时会话列表渲染到挂载点，卸载后清空", async () => {
  const side = document.createElement("div");
  document.body.appendChild(side);
  const f = fixture();
  wrapper = mount(Assistant, {
    props: {
      api: f.api,
      conversationId: sid,
      capabilities: capabilityFixture(),
      sideTarget: side,
    },
  });
  await flushPromises();
  expect(side.querySelector('[aria-label="会话区"]')!.textContent).toContain(
    "最近办理",
  );
  expect(wrapper.find('[aria-label="会话区"]').exists()).toBe(false);
  wrapper.unmount();
  wrapper = undefined;
  expect(side.innerHTML).toBe("");
});
