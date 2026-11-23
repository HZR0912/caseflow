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
  let submitted = false;
  let failRuns = !!options.failRunsOnce;
  let failSubmissions = !!options.failSubmissionsOnce;
  const api = vi.fn(async (path: string, init?: RequestInit) => {
    if (init?.method === "POST") {
      const body = JSON.parse(String(init.body));
      if (path === root) return { id: sid, business_type: body.business_type };
      if (path.endsWith("/turns")) {
        version++;
        turns.push({ ...body, version });
        return { turn_key: body.turn_key, version };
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
        revision: 1,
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
    return {
      id: sid,
      business_type: "offboarding",
      version,
      expires_at: "2099-01-01T00:00:00Z",
      turns: [...turns],
      proposals: options.proposal ? [{ revision: 1 }] : [],
      current_revision: options.proposal ? 1 : null,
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
    if (url.endsWith("/parent")) return {snapshot:{procurement:{}}};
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
    init?.method === "POST" ? { id: sid } : { items: [] },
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
