import { flushPromises, mount } from "@vue/test-utils";
import { describe, expect, it, vi } from "vitest";
import Assistant from "../src/AssistantConversation.vue";
import { token } from "../src/session";
import { capabilityFixture, employeeBusinesses } from "./capability-fixture";

const root = "/v1/assistant/conversations";
const intake = "/v1/assistant/procurement-intake";
const inquiries = "/v1/assistant/inquiries";
const sid = "00000000-0000-4000-8000-000000000099";
const intakeKey = (round: number) => `00000000-0000-4000-8000-${String(round).padStart(12, "0")}`;
const clarify = (round: number) => ({
  intent: "procurement_start", status: "clarify", action: "clarify", intake_key: intakeKey(round),
  ask: { question: "请说明需要几席？", options: [{ value: "2", label: "2 席" }] },
});
const ready = (round: number) => ({
  intent: "procurement_start", status: "ready", action: "start_procurement", intake_key: intakeKey(round),
  requirement: { item_id: "ci-seat", quantity: 2 },
});
const capabilities = capabilityFixture({ businesses: employeeBusinesses });
const policyQuote = "采购金额达到现行门槛的整单须按制度审批。";
const policy = {
  topic: "policy", status: "found", next_action: "none",
  items: [{ chunk_id: "approval-rule", version: "policy-v3", citation: "采购制度 §3", quote: policyQuote, char_start: 0, char_end: policyQuote.length }],
  approval_threshold: { threshold_cents: 500000, policy_version: "policy-v3" },
};
function expectPolicy(text: string) {
  expect(text).toContain(policyQuote);
  expect(text).toContain("采购制度 §3");
  expect(text).toContain("当前生效的采购审批门槛：¥5,000.00（policy-v3）");
}
const directoryResult = (itemId: string) => ({
  intent: "procurement_inquiry", status: "not_handled", action: "inquiry",
  inquiry: {
    topic: "directory_price", status: "found", next_action: "none",
    ...(itemId ? {
      item: { item_id: itemId, name: itemId }, quantity: 1,
      unit_price_cents: 5500, estimate_cents: 5500, currency: "CNY",
    } : { items: [] }),
  },
});

async function sendEntry(page: ReturnType<typeof mount>, text: string) {
  await page.get("textarea").setValue(text);
  await page.get("form").trigger("submit");
  await flushPromises();
}

describe("assistant unified single-entry contract", () => {
  it("routes online free-form inquiry to unified procurement-intake and renders price card with zero conversations", async () => {
    const query = "查一下持续集成工具的参考价";
    const api = vi.fn(async (path: string, init?: RequestInit) => {
      if (!init?.method) return { items: [], assistant_model: { available: true } };
      if (path === intake) {
        return {
          intent: "procurement_inquiry",
          status: "not_handled",
          action: "inquiry",
          inquiry: {
            topic: "directory_price",
            status: "found",
            next_action: "none",
            item: { item_id: "ci-seat", name: "持续集成席位" },
            quantity: 1,
            unit_price_cents: 5500,
            estimate_cents: 5500,
            currency: "CNY",
          },
        };
      }
      throw new Error("unexpected write " + path);
    });
    const page = mount(Assistant, {
      props: { api, capabilities: capabilityFixture({ businesses: employeeBusinesses }) },
    });
    try {
      await flushPromises();
      await sendEntry(page, query);
      const posts = api.mock.calls.filter(([, i]) => i?.method === "POST");
      expect(posts.map(([p]) => p)).toEqual([intake]);
      expect(JSON.parse(String(posts[0][1]?.body))).toEqual({
        content: query,
        context: [],
        unified: true,
      });
      expect(page.get("article.turn.me .say").text()).toBe(query);
      expect(page.get("article.turn:not(.me) .say").text()).toContain("持续集成席位（ci-seat）目录单价 ¥55.00");
      expect(page.emitted("select")).toBeUndefined();
    } finally {
      page.unmount();
    }
  });

  it.each([
    ["policy only", { intent: "procurement_inquiry", status: "not_handled", action: "inquiry" }, null],
    ["forbidden", { status: "forbidden", action: "forbidden", reply: "当前身份无权办理采购。" }, "当前身份无权办理采购。"],
    ["conflict", { status: "clarify", action: "reply", reply: "本轮操作相互冲突，未更改采购需求。" }, "本轮操作相互冲突，未更改采购需求。"],
    ["clarify after editing", clarify(1), "请说明需要几席？"],
    ["condition not met", { status: "condition_not_met", inventory: { available: 0 } }, "可复用席位不足，未开始办理。"],
  ] as const)("renders %s and the policy consultation on a single turn", async (scenario, response, signal) => {
    const query = "说明采购制度，并按本轮条件办理";
    const api = vi.fn(async (path: string, init?: RequestInit) => {
      if (!init?.method) return { items: [], assistant_model: { available: true } };
      if (path === intake) return { intent: "procurement_start", ...response, inquiry: policy };
      throw new Error("unexpected write " + path);
    });
    const page = mount(Assistant, { props: { api, capabilities: scenario === "forbidden" ? capabilityFixture() : capabilities } });
    try {
      await flushPromises();
      await sendEntry(page, query);
      expect(page.findAll("article.turn.me .say").map((n) => n.text())).toEqual([query]);
      const answers = page.findAll("article.turn:not(.me) .say");
      expect(answers).toHaveLength(1);
      if (signal) expect(answers[0].text()).toContain(signal);
      expectPolicy(answers[0].text());
      expect(answers[0].text()).not.toContain("开始办理采购");
      expect(page.emitted("select")).toBeUndefined();
      expect(api.mock.calls.filter(([, init]) => init?.method).map(([path]) => path)).toEqual([intake]);
      if (scenario === "clarify after editing") {
        const option = page.get('[data-testid="explanation-ask"] button');
        expect(option.text()).toBe("2 席");
        await option.trigger("click");
        await flushPromises();
        const writes = api.mock.calls.filter(([, init]) => init?.method);
        expect(writes.map(([path]) => path)).toEqual([intake, intake]);
        expect(JSON.parse(String(writes[1][1]?.body))).toEqual({ content: "2 席", context: [query], unified: true, intake_key: intakeKey(1) });
      }
    } finally {
      page.unmount();
    }
  });

  it("keeps a composite catalog result read-only even when procurement is allowed", async () => {
    const api = vi.fn(async (path: string, init?: RequestInit) => {
      if (!init?.method) return { items: [], assistant_model: { available: true } };
      if (path === intake) return { ...clarify(1), inquiry: directoryResult("ci-seat").inquiry };
      throw new Error("unexpected write " + path);
    });
    const page = mount(Assistant, { props: { api, capabilities } });
    try {
      await flushPromises();
      await sendEntry(page, "查价格，并办理持续集成席位");
      const answer = page.get("article.turn:not(.me) .say");
      expect(answer.text()).toContain("目录单价 ¥55.00");
      expect(answer.findAll("button").map((b) => b.text())).toEqual(["2 席"]);
      expect(api.mock.calls.filter(([, init]) => init?.method).map(([path]) => path)).toEqual([intake]);
    } finally {
      page.unmount();
    }
  });

  it.each(["conversation", "identity", "expired", "wrong sid", "different api", "already claimed"])("scopes ready consultation across route remounts: %s", async (boundary) => {
    const query = "办理两席持续集成工具，也请说明采购门槛";
    const priorUrl = location.href;
    const priorToken = token.value;
    const otherSid = "00000000-0000-4000-8000-000000000100";
    const savedTurns: { turn_key: string; content: string }[] = [];
    const api = vi.fn(async (path: string, init?: RequestInit) => {
      if (init?.method) {
        if (path === intake) return { ...ready(1), reply: "采购需求已明确。", inquiry: policy };
        if (path === root) return { id: sid, version: 0 };
        if (path === `${root}/${sid}/turns`) {
          const { turn_key, content } = JSON.parse(String(init.body));
          savedTurns.push({ turn_key, content });
          return { version: 1 };
        }
        throw new Error("unexpected write " + path);
      }
      if (path === `${root}/${sid}` || path === `${root}/${otherSid}`) return {
        id: path.split("/").at(-1), version: 1, business_type: "procurement",
        turns: savedTurns, proposals: [], submissions: [], expires_at: "2099-01-01T00:00:00Z",
      };
      return { items: [], assistant_model: { available: true } };
    });
    history.replaceState(null, "", "#/assistant");
    token.value = "first-identity";
    if (boundary === "expired" || boundary === "already claimed") vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    const entry = mount(Assistant, { props: {
      api, capabilities, onSelect: (id: string) => history.replaceState(null, "", `#/assistant/${id}`),
    } });
    const alternateApi = (path: string, init?: RequestInit) => api(path, init);
    const consultationSelector = '[aria-label="采购咨询结果"]';
    let entryUnmounted = false;
    let conversation: ReturnType<typeof mount> | undefined;
    async function remount(conversationId: string, request: typeof alternateApi = api) {
      conversation?.unmount();
      conversation = mount(Assistant, { props: { api: request, capabilities, conversationId } });
      await flushPromises();
      expect(conversation.findAll("article.turn.me .say").map((n) => n.text())).toEqual([query]);
      return conversation;
    }
    try {
      await flushPromises();
      await sendEntry(entry, query);
      expect(entry.emitted("select")).toEqual([[sid]]);
      entry.unmount();
      entryUnmounted = true;
      if (boundary === "expired") {
        await vi.advanceTimersByTimeAsync(30_001);
        expect((await remount(sid)).find(consultationSelector).exists()).toBe(false);
      } else {
        if (boundary === "wrong sid") {
          // Keep the intended URL so this exercises the receiving component's sid check.
          expect((await remount(otherSid)).find(consultationSelector).exists()).toBe(false);
          expect((await remount(sid)).find(consultationSelector).exists()).toBe(false);
        } else {
          if (boundary === "different api") {
            expect((await remount(sid, alternateApi)).find(consultationSelector).exists()).toBe(false);
          }
          if (boundary === "already claimed") await vi.advanceTimersByTimeAsync(29_999);
          const selected = await remount(sid);
          const consultations = selected.findAll(consultationSelector);
          expect(consultations).toHaveLength(1);
          expect(consultations[0].text()).toContain("采购需求已明确。");
          expectPolicy(consultations[0].text());
          expect(consultations[0].text()).not.toContain("开始办理采购");
          if (boundary === "conversation") {
            await selected.setProps({ conversationId: otherSid });
            await flushPromises();
            expect(selected.find(consultationSelector).exists()).toBe(false);
            await selected.setProps({ conversationId: sid });
          } else if (boundary === "identity") {
            token.value = "second-identity";
          } else {
            if (boundary === "already claimed") {
              await vi.advanceTimersByTimeAsync(2);
              expect(selected.findAll(consultationSelector)).toHaveLength(1);
            }
            await remount(sid);
          }
          await flushPromises();
          expect(conversation!.find(consultationSelector).exists()).toBe(false);
        }
      }
      expect(api.mock.calls.filter(([, init]) => init?.method).map(([path]) => path)).toEqual([intake, root, `${root}/${sid}/turns`]);
    } finally {
      if (!entryUnmounted) entry.unmount();
      conversation?.unmount();
      token.value = priorToken;
      history.replaceState(null, "", priorUrl);
      if (vi.isFakeTimers()) vi.useRealTimers();
    }
  });

  it("L04 preserves the pending key through conflict but sends no old key or context after withdrawal", async () => {
    const first = "给 emp 采购一席 ci-seat。";
    const conflict = "把 ci-seat 加到两席，同时删除这一行。审批门槛是多少？";
    const withdraw = "先取消本次采购，不买了。";
    const fresh = "给我办理一席 design-seat。";
    const conflictReply = "本轮采购操作相互冲突，本轮未更改采购需求。请确认要保留哪项操作。";
    const withdrawReply = "采购办理已暂停。本轮未创建或更改采购申请。";
    const api = vi.fn(async (path: string, init?: RequestInit) => {
      if (!init?.method) return { items: [], assistant_model: { available: true } };
      if (path !== intake) throw new Error("unexpected write " + path);
      switch (JSON.parse(String(init.body)).content) {
        case first: return clarify(1);
        case conflict: return { intent: "procurement_start", status: "clarify", action: "reply", reply: conflictReply, requirement: {}, ask: null, inquiry: policy };
        case withdraw: return { intent: "withdrawn", status: "not_handled", action: "reply", reply: withdrawReply, requirement: {} };
        case fresh: return clarify(2);
        default: throw new Error("unexpected intake content");
      }
    });
    const page = mount(Assistant, { props: { api, capabilities } });
    const answer = () => page.get('article.turn:not(.me)[data-latest] .say');
    try {
      await flushPromises();
      await sendEntry(page, first);
      expect(answer().find('[data-testid="explanation-ask"]').exists()).toBe(true);
      await sendEntry(page, conflict);
      expect(answer().text()).toContain(conflictReply);
      expectPolicy(answer().text());
      await sendEntry(page, withdraw);
      expect(answer().text()).toBe(withdrawReply);
      expect(answer().find('[data-testid="explanation-ask"]').exists()).toBe(false);
      await sendEntry(page, fresh);
      const writes = api.mock.calls.filter(([, init]) => init?.method);
      expect(writes.map(([path]) => path)).toEqual([intake, intake, intake, intake]);
      expect(writes.map(([, init]) => JSON.parse(String(init?.body)))).toEqual([
        { content: first, context: [], unified: true },
        { content: conflict, context: [first], unified: true, intake_key: intakeKey(1) },
        { content: withdraw, context: [first], unified: true, intake_key: intakeKey(1) },
        { content: fresh, context: [], unified: true },
      ]);
      expect(page.emitted("select")).toBeUndefined();
    } finally {
      page.unmount();
    }
  });

  it.each([["emp", true], ["intern", false]] as const)("L05 scopes the offboarding route reply for %s", async (_actor, canStart) => {
    const query = "我需要办理离职交接，交回账号权限，请问该从哪里办理？";
    const api = vi.fn(async (path: string, init?: RequestInit) => {
      if (!init?.method) return { items: [], assistant_model: { available: true } };
      if (path !== intake) throw new Error("unexpected write " + path);
      return {
        intent: "none", status: "not_handled", action: "route_business",
        routing: { kind: "business", business: "offboarding", second: null, can_start: canStart },
      };
    });
    const page = mount(Assistant, { props: { api, capabilities: canStart ? capabilities : capabilityFixture() } });
    try {
      await flushPromises();
      await sendEntry(page, query);
      const answer = page.get('article.turn:not(.me)[data-latest] .say');
      expect(answer.text()).toContain(canStart ? "这是离职交接的事。" : "这是离职交接的事，当前身份无权办理。");
      expect(answer.findAll("button").map((button) => button.text())).toEqual(canStart ? ["开始办理离职交接"] : []);
      expect(page.emitted("select")).toBeUndefined();
      const writes = api.mock.calls.filter(([, init]) => init?.method);
      expect(writes.map(([path]) => path)).toEqual([intake]);
      expect(JSON.parse(String(writes[0][1]?.body))).toEqual({ content: query, context: [], unified: true });
    } finally {
      page.unmount();
    }
  });

  it("sends online intern natural phrasing without keywords to unified intake and renders visible refusal", async () => {
    const utterance = "为文档工作申请设计工具许可证";
    const refusal = "当前身份无权办理采购。";
    const api = vi.fn(async (path: string, init?: RequestInit) => {
      if (!init?.method) return { items: [], assistant_model: { available: true } };
      if (path === intake) {
        return {
          intent: "procurement_start",
          status: "forbidden",
          action: "forbidden",
          reply: refusal,
        };
      }
      throw new Error("unexpected write " + path);
    });
    const page = mount(Assistant, {
      props: { api, capabilities: capabilityFixture() },
    });
    try {
      await flushPromises();
      await sendEntry(page, utterance);
      const posts = api.mock.calls.filter(([, i]) => i?.method === "POST");
      expect(posts.map(([p]) => p)).toEqual([intake]);
      expect(JSON.parse(String(posts[0][1]?.body))).toEqual({
        content: utterance,
        context: [],
        unified: true,
      });
      expect(page.get("article.turn.me .say").text()).toBe(utterance);
      expect(page.get("article.turn:not(.me) .say").text()).toContain("无权");
      expect(page.emitted("select")).toBeUndefined();
    } finally {
      page.unmount();
    }
  });

  it("keeps rolling refusal context for cross-dept back_emp across rounds with zero conversations", async () => {
    const turn1 = "替 back_emp 申请一席设计工具";
    const turn2 = "不用换人，就给 back_emp 办";
    const scopeReply = "接收人不在可办理范围内，仅支持为本人或同部门成员办理。";
    const bodies: unknown[] = [];
    const api = vi.fn(async (path: string, init?: RequestInit) => {
      if (!init?.method) return { items: [], assistant_model: { available: true } };
      if (path === intake) {
        bodies.push(JSON.parse(String(init.body)));
        return {
          intent: "procurement_start",
          status: "forbidden",
          action: "forbidden",
          ask: { question: scopeReply },
        };
      }
      throw new Error("unexpected write " + path);
    });
    const page = mount(Assistant, {
      props: { api, capabilities: capabilityFixture({ businesses: employeeBusinesses }) },
    });
    try {
      await flushPromises();
      await sendEntry(page, turn1);
      await sendEntry(page, turn2);
      expect(bodies).toEqual([
        { content: turn1, context: [], unified: true },
        { content: turn2, context: [turn1], unified: true },
      ]);
      expect(page.findAll("article.turn.me .say").map((n) => n.text())).toEqual([turn1, turn2]);
      expect(page.findAll("article.turn:not(.me) .say").map((n) => n.text())).toEqual([scopeReply, scopeReply]);
      expect(page.emitted("select")).toBeUndefined();
    } finally {
      page.unmount();
    }
  });

  it("continues with the signed key and replays every intake turn with its own key", async () => {
    const round1 = "想给前端团队加购持续集成席位";
    const round2 = "用于部署发布";
    const rounds = [round1, round2, "2 席"];
    const api = vi.fn(async (path: string, init?: RequestInit) => {
      if (!init?.method) return { items: [], assistant_model: { available: true } };
      const body = JSON.parse(String(init.body));
      if (path === intake) {
        const index = rounds.indexOf(body.content);
        return index === 2 ? ready(3) : { ...clarify(index + 1), requirement: { item_id: "ci-seat", department_id: "front" } };
      }
      if (path === root) return { id: sid, version: 0 };
      if (path === `${root}/${sid}/turns`) return { version: body.expected_version + 1 };
      throw new Error("unexpected write " + path);
    });
    const page = mount(Assistant, { props: { api, capabilities } });
    try {
      await flushPromises();
      await sendEntry(page, round1);
      await sendEntry(page, round2);
      expect(page.emitted("select")).toBeUndefined();
      await page.get('[data-testid="explanation-ask"] button').trigger("click");
      await flushPromises();

      const posts = api.mock.calls.filter(([, i]) => i?.method === "POST");
      expect(posts.map(([p]) => p)).toEqual([intake, intake, intake, root, ...rounds.map(() => `${root}/${sid}/turns`)]);
      const bodies = posts.map(([, i]) => JSON.parse(String(i?.body)));
      expect(bodies.slice(0, 3)).toEqual(rounds.map((content, index) => ({
        content, context: rounds.slice(0, index), unified: true,
        ...(index ? { intake_key: intakeKey(index) } : {}),
      })));
      expect(bodies[3]).toEqual({ business_type: "procurement", procurement_intake: { ...bodies[2], intake_key: intakeKey(3) } });
      expect(bodies.slice(4)).toMatchObject(rounds.map((content, index) => ({
        content, expected_version: index, intake_key: intakeKey(index + 1), facts: { procurement_item_id: "ci-seat" },
      })));
      expect(page.emitted("select")).toEqual([[sid]]);
    } finally {
      page.unmount();
    }
  });

  it("replays the same create and turn payloads after lost create and turn responses", async () => {
    const first = "申请持续集成工具";
    const last = "需要两席";
    let creates = 0;
    let turnWrites = 0;
    const api = vi.fn(async (path: string, init?: RequestInit) => {
      if (!init?.method) return { items: [], assistant_model: { available: true } };
      const body = JSON.parse(String(init.body));
      if (path === intake) return body.content === first ? clarify(1) : ready(2);
      if (path === root) {
        if (++creates === 1) throw new Error("create timed out");
        return { id: sid, version: creates === 2 ? 0 : 2 };
      }
      if (path === `${root}/${sid}/turns`) {
        if (++turnWrites === 2) throw new Error("turn timed out");
        return { version: body.expected_version + 1 };
      }
      throw new Error("unexpected write " + path);
    });
    const page = mount(Assistant, { props: { api, capabilities } });
    const posts = (path: string) => api.mock.calls.filter(([p, i]) => p === path && i?.method === "POST").map(([, i]) => i);
    try {
      await flushPromises();
      await sendEntry(page, first);
      await sendEntry(page, last);
      expect(page.get('[role="alert"]').text()).toContain("create timed out");
      expect(page.emitted("select")).toBeUndefined();
      await sendEntry(page, last);
      expect(page.get('[role="alert"]').text()).toContain("turn timed out");
      expect(page.emitted("select")).toBeUndefined();
      await sendEntry(page, last);
      expect(page.emitted("select")).toEqual([[sid]]);
      expect(posts(intake)).toHaveLength(2);
      const createPosts = posts(root);
      expect(createPosts).toHaveLength(3);
      expect(createPosts).toEqual(Array(3).fill(createPosts[0]));
      expect(new Headers(createPosts[0]?.headers).get("Idempotency-Key")).toBeTruthy();
      expect(JSON.parse(String(createPosts[0]?.body)).procurement_intake.intake_key).toBe(intakeKey(2));
      const turnBodies = posts(`${root}/${sid}/turns`).map((i) => JSON.parse(String(i?.body)));
      expect(turnBodies).toHaveLength(4);
      expect(turnBodies.slice(2)).toEqual(turnBodies.slice(0, 2));
      expect(turnBodies.slice(0, 2)).toMatchObject([
        { content: first, expected_version: 0, intake_key: intakeKey(1), turn_key: expect.any(String) },
        { content: last, expected_version: 1, intake_key: intakeKey(2), turn_key: expect.any(String) },
      ]);
      expect(turnBodies[0].turn_key).not.toBe(turnBodies[1].turn_key);
      expect(page.get("textarea").element.value).toBe("");
    } finally {
      page.unmount();
    }
  });

  it.each([
    ["forbidden", { intent: "procurement_start", status: "forbidden", action: "forbidden", reply: "无权办理采购" }],
    ["condition_not_met", { intent: "procurement_start", status: "condition_not_met", action: "condition_not_met", reply: "可复用席位不足" }],
    ["withdrawn", { intent: "withdrawn", status: "not_handled", action: "reply", reply: "已暂停采购" }],
    ["unavailable", { intent: "procurement_start", status: "unavailable", action: "unavailable", reply: "暂时无法核实" }],
    ["expired key", { intent: "procurement_start", status: "clarify", ask: { type: "restart", question: "请重新说明完整采购需求" } }],
  ])("drops pending turns and catalog selection on %s", async (_case, terminal) => {
    const bodies: unknown[] = [];
    const api = vi.fn(async (path: string, init?: RequestInit) => {
      if (!init?.method) return { items: [], assistant_model: { available: true } };
      if (path !== intake) throw new Error("unexpected write " + path);
      const body = JSON.parse(String(init.body));
      bodies.push(body);
      if (bodies.length === 1) return directoryResult("ci-seat");
      if (bodies.length === 3) return terminal;
      return clarify(1);
    });
    const page = mount(Assistant, { props: { api, capabilities } });
    try {
      await flushPromises();
      await sendEntry(page, "ci-seat 目录价");
      await sendEntry(page, "申请采购 ci-seat");
      await sendEntry(page, "补充本轮需求");
      expect(page.find('[data-testid="explanation-ask"]').exists()).toBe(false);
      await sendEntry(page, "给我办理 design-seat");
      expect(bodies[2]).toEqual({ content: "补充本轮需求", context: ["ci-seat", "申请采购 ci-seat"], unified: true, item_id: "ci-seat", intake_key: intakeKey(1) });
      expect(bodies[3]).toEqual({ content: "给我办理 design-seat", context: [], unified: true });
      expect(page.emitted("select")).toBeUndefined();
    } finally {
      page.unmount();
    }
  });

  it.each(["design-seat", "ci-seat", ""])("clears pending keys after a catalog requery (%s)", async (nextItem) => {
    const bodies: unknown[] = [];
    const api = vi.fn(async (path: string, init?: RequestInit) => {
      if (!init?.method) return { items: [], assistant_model: { available: true } };
      if (path !== intake) throw new Error("unexpected write " + path);
      bodies.push(JSON.parse(String(init.body)));
      if (bodies.length === 1) return directoryResult("ci-seat");
      if (bodies.length === 3) return directoryResult(nextItem);
      return clarify(1);
    });
    const page = mount(Assistant, { props: { api, capabilities } });
    try {
      await flushPromises();
      await sendEntry(page, "ci-seat 的目录价");
      await sendEntry(page, "准备办理持续集成席位");
      await sendEntry(page, "重新查一下目录");
      expect(page.find('[data-testid="explanation-ask"]').exists()).toBe(false);
      await sendEntry(page, "申请采购两席");
      expect(bodies[3]).toEqual({ content: "申请采购两席", context: nextItem ? [nextItem] : [], unified: true, ...(nextItem ? { item_id: nextItem } : {}) });
      expect(page.emitted("select")).toBeUndefined();
    } finally {
      page.unmount();
    }
  });

  it.each(["switch conversation", "unmount"])("ignores a delayed ready response after %s", async (boundary) => {
    let resolveIntake!: (value: ReturnType<typeof ready>) => void;
    const delayed = new Promise<ReturnType<typeof ready>>((resolve) => { resolveIntake = resolve; });
    const bodies: unknown[] = [];
    const api = vi.fn(async (path: string, init?: RequestInit) => {
      if (!init?.method) {
        if (path === root) return { items: [], assistant_model: { available: true } };
        if (path === `${root}/${sid}`) return { id: sid, version: 0, business_type: "procurement", turns: [], proposals: [], submissions: [], expires_at: "2099-01-01T00:00:00Z" };
        return { items: [] };
      }
      if (path !== intake) throw new Error("unexpected write " + path);
      bodies.push(JSON.parse(String(init.body)));
      return bodies.length === 2 ? delayed : clarify(bodies.length);
    });
    let page = mount(Assistant, { props: { api, capabilities } });
    try {
      await flushPromises();
      await sendEntry(page, "申请两席持续集成工具");
      await sendEntry(page, "给前端使用");
      expect(bodies[1]).toMatchObject({ intake_key: intakeKey(1) });
      if (boundary === "switch conversation") {
        await page.setProps({ conversationId: sid });
        await flushPromises();
        await page.setProps({ conversationId: undefined });
        await flushPromises();
      } else {
        page.unmount();
        page = mount(Assistant, { props: { api, capabilities } });
        await flushPromises();
      }
      resolveIntake(ready(2));
      await flushPromises();
      expect(page.emitted("select")).toBeUndefined();
      expect(page.find('[data-testid="explanation-ask"]').exists()).toBe(false);
      await sendEntry(page, "申请另一项采购");
      expect(bodies[2]).toEqual({ content: "申请另一项采购", context: [], unified: true });
      expect(api.mock.calls.filter(([, i]) => i?.method).map(([p]) => p)).toEqual([intake, intake, intake]);
    } finally {
      page.unmount();
    }
  });

  it("discards a clarification when the model changes modes or the user starts a new conversation", async () => {
    let available = true;
    const bodies: unknown[] = [];
    const api = vi.fn(async (path: string, init?: RequestInit) => {
      if (!init?.method) return { items: [], assistant_model: { available } };
      if (path !== intake) throw new Error("unexpected write " + path);
      bodies.push(JSON.parse(String(init.body)));
      return clarify(bodies.length);
    });
    const page = mount(Assistant, { props: { api, capabilities } });
    try {
      await flushPromises();
      await sendEntry(page, "在线采购 ci-seat");
      available = false;
      await page.findAll("button").find((b) => b.text() === "重新读取")!.trigger("click");
      await flushPromises();
      expect(page.find('[data-testid="explanation-ask"]').exists()).toBe(false);
      await sendEntry(page, "离线采购 design-seat");
      await page.get(".side-new").trigger("click");
      await sendEntry(page, "另开采购 code-seat");
      expect(bodies).toEqual([
        { content: "在线采购 ci-seat", context: [], unified: true },
        { content: "离线采购 design-seat", context: [] },
        { content: "另开采购 code-seat", context: [] },
      ]);
    } finally {
      page.unmount();
    }
  });

  it("shows an explicit limit on the eighth clarification without truncating the request history", async () => {
    const rounds = Array.from({ length: 8 }, (_, i) => `采购澄清 ${i + 1}`);
    const bodies: unknown[] = [];
    const api = vi.fn(async (path: string, init?: RequestInit) => {
      if (!init?.method) return { items: [], assistant_model: { available: true } };
      if (path !== intake) throw new Error("unexpected write " + path);
      bodies.push(JSON.parse(String(init.body)));
      return clarify(bodies.length);
    });
    const page = mount(Assistant, { props: { api, capabilities } });
    try {
      await flushPromises();
      for (const text of rounds) await sendEntry(page, text);
      expect(bodies).toEqual(rounds.map((content, index) => ({
        content, context: rounds.slice(0, index), unified: true, ...(index ? { intake_key: intakeKey(index) } : {}),
      })));
      expect(page.text()).toContain("已达到 8 轮澄清上限");
      expect(page.find('[data-testid="explanation-ask"]').exists()).toBe(false);
      expect(page.emitted("select")).toBeUndefined();
      await sendEntry(page, "重新说明完整采购需求");
      expect(bodies[8]).toEqual({ content: "重新说明完整采购需求", context: [], unified: true });
    } finally {
      page.unmount();
    }
  });

  it("renders non-binding catalog reference disclaimer on design-seat directory price cards", async () => {
    const api = vi.fn(async (path: string, init?: RequestInit) => {
      if (!init?.method) return { items: [], assistant_model: { available: true } };
      if (path === intake) {
        return {
          intent: "none",
          status: "not_handled",
          action: "inquiry",
          inquiry: {
            topic: "directory_price",
            status: "found",
            next_action: "none",
            item: { item_id: "design-seat", name: "设计工具席位" },
            quantity: 1,
            unit_price_cents: 259900,
            estimate_cents: 259900,
            currency: "CNY",
          },
        };
      }
      throw new Error("unexpected write " + path);
    });
    const page = mount(Assistant, {
      props: { api, capabilities: capabilityFixture({ businesses: employeeBusinesses }) },
    });
    try {
      await flushPromises();
      await sendEntry(page, "麻烦查一下设计软件工具的目录价位和币种");
      const reply = page.get("article.turn:not(.me) .say").text();
      expect(reply).toContain("设计工具席位（design-seat）目录单价 ¥2,599.00");
      expect(reply).toContain("按目录价估算，仅供参考，不构成正式报价");
      expect(page.emitted("select")).toBeUndefined();
    } finally {
      page.unmount();
    }
  });

  it("renders other_business card in inquiryHistory and creates onboarding only after clicking button", async () => {
    const text = "给新同事李四办理入职账号";
    const api = vi.fn(async (path: string, init?: RequestInit) => {
      if (!init?.method) return { items: [], assistant_model: { available: true } };
      if (path === intake) {
        return {
          intent: "other_business",
          status: "not_handled",
          action: "route_business",
          routing: { kind: "business", business: "onboarding", can_start: true },
          reply: "请确认是否进入入职资源办理。",
        };
      }
      if (path === root) return { id: sid, version: 0 };
      if (path === `${root}/${sid}/turns`) return { version: 1 };
      if (path === `${root}/${sid}/runs`) return { status: "completed" };
      throw new Error("unexpected write " + path);
    });
    const page = mount(Assistant, {
      props: { api, capabilities: capabilityFixture({ businesses: employeeBusinesses }) },
    });
    try {
      await flushPromises();
      await sendEntry(page, text);
      expect(page.get("article.turn.me .say").text()).toBe(text);
      expect(page.get("article.turn:not(.me) .say").text()).toContain("这是入职资源的事");
      expect(page.emitted("select")).toBeUndefined();
      expect(api.mock.calls.filter(([, i]) => i?.method === "POST").map(([p]) => p)).toEqual([intake]);

      const btn = page.findAll("button").find((b) => b.text() === "开始办理入职资源")!;
      await btn.trigger("click");
      await flushPromises();
      const posts = api.mock.calls.filter(([, i]) => i?.method === "POST");
      expect(posts.map(([p]) => p)).toEqual([intake, root, `${root}/${sid}/turns`, `${root}/${sid}/runs`]);
      expect(JSON.parse(String(posts[1][1]?.body))).toEqual({ business_type: "onboarding" });
      expect(page.emitted("select")).toEqual([[sid]]);
    } finally {
      page.unmount();
    }
  });

  it("renders chitchat/out_of_scope/quote replies without conversations and blocks pure affirmative locally", async () => {
    const replies: Record<string, { intent: string; reply: string }> = {
      "你好呀": { intent: "chitchat", reply: "你好，请告诉我需要办理什么软件采购或咨询事项。" },
      "今天天气怎么样": { intent: "out_of_scope", reply: "我只处理企业办事与软件采购相关事项。" },
      "直接给我发个正式报价单": { intent: "procurement_quote", reply: "请先明确商品和数量建立采购草稿，再申请正式报价。" },
    };
    const api = vi.fn(async (path: string, init?: RequestInit) => {
      if (!init?.method) return { items: [], assistant_model: { available: true } };
      if (path === intake) {
        const { content } = JSON.parse(String(init.body));
        const match = replies[content];
        return { intent: match.intent, status: "not_handled", action: "reply", reply: match.reply };
      }
      throw new Error("unexpected write " + path);
    });
    const page = mount(Assistant, {
      props: { api, capabilities: capabilityFixture({ businesses: employeeBusinesses }) },
    });
    try {
      await flushPromises();
      await sendEntry(page, "好的");
      expect(api.mock.calls.filter(([, i]) => i?.method === "POST")).toEqual([]);
      expect(page.text()).toContain("请明确要办理的采购需求。单独确认不会开始办理或提交申请。");

      for (const [text, { reply }] of Object.entries(replies)) {
        await sendEntry(page, text);
        expect(page.text()).toContain(reply);
      }
      const posts = api.mock.calls.filter(([, i]) => i?.method === "POST");
      expect(posts.map(([p]) => p)).toEqual([intake, intake, intake]);
      expect(page.emitted("select")).toBeUndefined();
    } finally {
      page.unmount();
    }
  });

  it("preserves offline rule fallback when model is unavailable", async () => {
    const api = vi.fn(async (path: string, init?: RequestInit) => {
      if (!init?.method) return { items: [], assistant_model: { available: false } };
      if (path === inquiries) {
        return {
          topic: "directory_price",
          status: "found",
          next_action: "none",
          item: { item_id: "ci-seat", name: "持续集成席位" },
          quantity: 1,
          unit_price_cents: 5500,
          estimate_cents: 5500,
          currency: "CNY",
        };
      }
      if (path === intake) {
        return { status: "clarify", ask: { question: "请确认使用人。" } };
      }
      throw new Error("unexpected write " + path);
    });
    const page = mount(Assistant, {
      props: { api, capabilities: capabilityFixture({ businesses: employeeBusinesses }) },
    });
    try {
      await flushPromises();
      await sendEntry(page, "ci-seat 多少钱？");
      await sendEntry(page, "申请采购两席 ci-seat");
      const posts = api.mock.calls.filter(([, i]) => i?.method === "POST");
      expect(posts.map(([p]) => p)).toEqual([inquiries, intake]);
      expect(JSON.parse(String(posts[0][1]?.body))).toEqual({
        topic: "directory_price",
        text: "ci-seat 多少钱？",
      });
      expect(JSON.parse(String(posts[1][1]?.body))).toEqual({
        content: "申请采购两席 ci-seat",
        context: ["ci-seat"],
      });
      expect(page.text()).toContain("请确认使用人。");
      expect(page.emitted("select")).toBeUndefined();
    } finally {
      page.unmount();
    }
  });

  it("resets unmatched item attempts before accepting a valid SKU lacking purpose and blocks pure confirmation", async () => {
    const catalogOptions = [
      { value: "code-seat", label: "代码托管席位" },
      { value: "design-seat", label: "设计工具席位" },
      { value: "ci-seat", label: "持续集成席位" },
    ];
    const intakePayloads: any[] = [];
    const savedTurns: { turn_key: string; content: string }[] = [];
    const api = vi.fn(async (path: string, init?: RequestInit) => {
      if (!init?.method) {
        if (path === `${root}/${sid}`) {
          return {
            id: sid, version: 2, business_type: "procurement",
            turns: savedTurns, proposals: [], submissions: [], expires_at: "2099-01-01T00:00:00Z",
          };
        }
        return { items: [], assistant_model: { available: true } };
      }
      const payload = JSON.parse(String(init.body));
      if (path === intake) {
        intakePayloads.push(payload);
        if (payload.content.includes("CI 并发席位")) {
          return {
            intent: "start", status: "clarify", intake_key: intakeKey(1),
            requirement: { intent: "start", lines: [{ line_id: "L1", item_id: null, quantity: 2 }], deferred_assignment: true },
            ask: { type: "item", question: "这次需要采购哪款商品？", options: catalogOptions },
          };
        }
        if (payload.content.includes("未知超算软件")) {
          return {
            intent: "start", status: "clarify", intake_key: intakeKey(2),
            requirement: { intent: "start", lines: [{ line_id: "L1", item_id: null, quantity: 2 }], deferred_assignment: true, purpose: "研发构建" },
            ask: { type: "item", question: "这次需要采购哪款商品？", options: catalogOptions },
          };
        }
        if (payload.content === "先买后分配，采购2席 ci-seat") {
          expect(payload.intake_key).toBeUndefined();
          expect(payload.context).toEqual([]);
          return {
            intent: "start", status: "clarify", intake_key: intakeKey(3),
            requirement: { intent: "start", item_id: "ci-seat", lines: [{ line_id: "L1", item_id: "ci-seat", quantity: 2 }], deferred_assignment: true },
            ask: { type: "purpose", question: "这次采购的用途是什么？", options: [] },
          };
        }
        expect(payload.intake_key).toBe(intakeKey(3));
        return {
          intent: "start", status: "ready", action: "start_procurement", intake_key: intakeKey(4),
          requirement: { intent: "start", item_id: "ci-seat", quantity: 2, deferred_assignment: true, purpose: "下季度研发持续集成构建" },
        };
      }
      if (path === root) return { id: sid, version: 0 };
      if (path === `${root}/${sid}/turns`) {
        savedTurns.push({ turn_key: payload.turn_key, content: payload.content });
        return { version: savedTurns.length };
      }
      throw new Error("unexpected write " + path);
    });
    const page = mount(Assistant, {
      props: { api, capabilities: capabilityFixture({ businesses: employeeBusinesses }) },
    });
    try {
      await flushPromises();
      await sendEntry(page, "先买后分配，采购2席 CI 并发席位");
      expect(page.findAll('[data-testid="explanation-ask"] button').map((b) => b.text())).toEqual([
        "代码托管席位", "设计工具席位", "持续集成席位",
      ]);
      expect(page.emitted("select")).toBeUndefined();

      await sendEntry(page, "先买后分配，采购2席未知超算软件，用于研发构建。");
      expect(page.findAll('[data-testid="explanation-ask"] button')).toHaveLength(3);
      expect(page.emitted("select")).toBeUndefined();

      await sendEntry(page, "先买后分配，采购2席 ci-seat");
      expect(page.text()).toContain("这次采购的用途是什么？");
      expect(page.emitted("select")).toBeUndefined();

      await sendEntry(page, "好的");
      expect(page.text()).toContain("单独确认不会开始办理或提交申请");
      expect(page.emitted("select")).toBeUndefined();

      await sendEntry(page, "用于下季度研发持续集成构建");
      expect(page.emitted("select")).toEqual([[sid]]);
      expect(savedTurns.map((t) => t.content)).toEqual([
        "先买后分配，采购2席 ci-seat",
        "用于下季度研发持续集成构建",
      ]);
      expect(intakePayloads.map((p) => p.intake_key ?? null)).toEqual([null, null, null, intakeKey(3)]);
    } finally {
      page.unmount();
    }
  });
});
