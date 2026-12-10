import { flushPromises, mount } from "@vue/test-utils";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import App from "../src/App.vue";
import AssistantConversation from "../src/AssistantConversation.vue";
import { token } from "../src/session";
import { capabilityFixture, employeeBusinesses } from "./capability-fixture";

const requests = "/v1/approval-requests";
const identityPath = `${requests}/identity`;
const capabilitiesPath = "/v1/workspace/capabilities";
const intake = "/v1/assistant/procurement-intake";
const conversations = "/v1/assistant/conversations";
const sid = "00000000-0000-4000-8000-000000000099";
const detailPath = `${conversations}/${sid}`;
const turnsPath = `${detailPath}/turns`;
const entryHash = "#/assistant";
const threadHash = `${entryHash}/${sid}`;
const contents = ["请给 emp 采购一席 ci-seat，预算不超过 200 元。", "自动构建验证"];
const draft = {
  lines: [{ item_id: "ci-seat", quantity: 1, assignee_ids: ["emp"] }],
  purpose: contents[1],
  budget_cents: 20_000,
  assignment_intent: "assign_now",
};
const requirement = { ...draft, intent: "procurement_start" };
const firstAccount = "lead";
const keys = [
  "00000000-0000-4000-8000-000000000101",
  "00000000-0000-4000-8000-000000000102",
];
const policyQuote = "采购金额达到现行门槛须按制度审批。";

function deferredResponse() {
  let resolve!: (response: Response) => void;
  let reject!: (reason?: unknown) => void;
  const deferred = {
    promise: new Promise<Response>((finish, fail) => {
      resolve = finish;
      reject = fail;
    }),
    resolve: (response: Response) => resolve(response),
    reject: (reason?: unknown) => reject(reason),
    signal: undefined as AbortSignal | undefined,
  };
  return deferred;
}
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });
const currentCapabilities = () => json(capabilityFixture({ recommended_view: "assistant", businesses: employeeBusinesses }));
const identity = (id = firstAccount) => ({ id, tenant: "test", department_id: "eng", role: id === firstAccount ? "manager" : "employee" });
let app: ReturnType<typeof mount> | undefined;
let priorUrl: string;
let priorToken: string;

beforeEach(() => {
  priorUrl = location.href;
  priorToken = token.value;
  history.replaceState(null, "", entryHash);
  vi.spyOn(document, "hidden", "get").mockReturnValue(false);
  vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
});

afterEach(() => {
  app?.unmount();
  app = undefined;
  token.value = priorToken;
  history.replaceState(null, "", priorUrl);
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

function serve({ withRequest = false } = {}) {
  const lastTurn = deferredResponse();
  const pollIdentity = deferredResponse();
  const threadIdentity = deferredResponse();
  let capabilitiesBarrier: ReturnType<typeof deferredResponse> | undefined;
  const holdNextCapabilities = () => (capabilitiesBarrier = deferredResponse());
  const turns: { turn_key: string; content: string; role: string; version: number }[] = [];
  let intakeReads = 0;
  let initialAccountReads = 0;
  let currentIdentity = identity();
  const finishThreadIdentity = (id = firstAccount) => {
    currentIdentity = identity(id);
    threadIdentity.resolve(json(currentIdentity));
  };
  const fetch = vi.fn(async (url: string, init: RequestInit) => {
    const actor = new Headers(init.headers).get("Authorization")!.slice(7);
    if (url === identityPath) {
      if (actor !== firstAccount) return json(identity(actor));
      if (++initialAccountReads === 2) return pollIdentity.promise;
      if (location.hash === threadHash) return threadIdentity.promise;
      return json(currentIdentity);
    }
    if (url === capabilitiesPath) {
      if (capabilitiesBarrier) {
        const barrier = capabilitiesBarrier;
        capabilitiesBarrier = undefined;
        barrier.signal = init.signal ?? undefined;
        return barrier.promise;
      }
      return currentCapabilities();
    }
    if (url === requests) return json({ items: withRequest ? [{
      id: "current-request", requester: firstAccount, business_type: "procurement",
      workflow_version: 2, status: "awaiting_approval",
    }] : [] });
    if (init.method === "POST") {
      if (url === intake) {
        if (++intakeReads === 1) return json({
          intent: "procurement_start", status: "clarify", action: "clarify", intake_key: keys[0],
          ask: { type: "purpose", question: "采购用途是什么？" },
        });
        return json({
          intent: "procurement_start", status: "ready", action: "start_procurement", intake_key: keys[1],
          requirement,
          inquiry: {
            topic: "policy", status: "found", next_action: "none",
            items: [{ chunk_id: "rule", version: "v1", citation: "采购制度 §3", quote: policyQuote, char_start: 0, char_end: policyQuote.length }],
          },
        });
      }
      if (url === conversations) return json({ id: sid, version: 0 });
      if (url === turnsPath) {
        const { turn_key, content } = JSON.parse(String(init.body));
        turns.push({ turn_key, content, role: "user", version: turns.length + 1 });
        return turns.length === 2 ? lastTurn.promise : json({ version: 1 });
      }
    } else {
      if (url === conversations) return json({ items: [], assistant_model: { available: true } });
      if (url === detailPath) return json({
        id: sid, version: 2, business_type: "procurement", turns, proposals: [], submissions: [],
        expires_at: "2099-01-01T00:00:00Z", requirement_state: requirement,
      });
      if (url === `${detailPath}/events` || url === `${detailPath}/unfinished`) return json({ items: [] });
      if (url === `${detailPath}/procurement-workspace`) return json({ version: 2, draft, request_ref: null });
      if (url === `${detailPath}/procurement-options`) return json({
        catalog: [{ item_id: "ci-seat", name: "持续集成席位", vendor: "test" }],
        people: [{ id: "emp", display_name: "使用人", department_id: "eng" }],
        licenses: [], requests: [],
      });
    }
    throw new Error(`unexpected request: ${init.method ?? "GET"} ${url}`);
  });
  vi.stubGlobal("fetch", fetch);
  app = mount(App, { attachTo: document.body });
  const paths = () => fetch.mock.calls.map(([url]) => url);
  const writes = () => fetch.mock.calls.filter(([, init]) => init.method === "POST").map(([url]) => url);
  return { lastTurn, pollIdentity, finishThreadIdentity, paths, writes, holdNextCapabilities };
}

async function login(accessCode: string) {
  await app!.get("#credential").setValue(accessCode);
  await app!.get(".login-card").trigger("submit");
  await flushPromises();
  expect(app!.get(".account strong").text()).toBe(accessCode);
  expect(location.hash).toBe(entryHash);
}

async function startTwoTurnProcurement() {
  await login(firstAccount);
  for (const text of contents) {
    await app!.get("textarea").setValue(text);
    await app!.get("form").trigger("submit");
    await flushPromises();
  }
  expect(location.hash).toBe(entryHash);
  expect(app!.getComponent(AssistantConversation).emitted("select")).toBeUndefined();
}

const expectedWrites = [intake, intake, conversations, turnsPath, turnsPath];
const button = (name: string) => app!.findAll("button").find((node) => node.text() === name)!;

it("hands off the same saved thread while the 15s silent refresh is waiting for identity", async () => {
  const { lastTurn, pollIdentity, finishThreadIdentity, paths, writes } = serve();
  await startTwoTurnProcurement();
  const entry = app!.getComponent(AssistantConversation);
  expect(writes()).toEqual(expectedWrites);
  expect(paths().filter((path) => path === identityPath)).toHaveLength(1);
  expect(app!.get("#main-content").attributes("aria-busy")).toBe("false");

  await vi.advanceTimersByTimeAsync(15_000);
  expect(paths().filter((path) => path === identityPath)).toHaveLength(2);
  expect(paths().at(-1)).toBe(identityPath);
  expect(app!.get("#main-content").attributes("aria-busy")).toBe("true");
  lastTurn.resolve(json({ version: 2 }));
  await flushPromises();
  expect(entry.emitted("select")).toEqual([[sid]]);

  const hashBeforePollCompletes = location.hash;
  const beforePollCompletes = paths();
  pollIdentity.resolve(json(identity()));
  await flushPromises();
  expect(location.hash).toBe(threadHash);
  expect(hashBeforePollCompletes).toBe(threadHash);
  // Accepting the event must not bypass the normal identity/capability revalidation.
  expect(beforePollCompletes.slice(-2)).toEqual([identityPath, identityPath]);
  expect(paths()).toEqual(beforePollCompletes);
  finishThreadIdentity();
  await flushPromises();
  expect(paths().slice(beforePollCompletes.length, beforePollCompletes.length + 4))
    .toEqual([capabilitiesPath, requests, conversations, detailPath]);
  expect(app!.findAll("article.turn.me .say").map((turn) => turn.text())).toEqual(contents);
  expect(app!.get('[aria-label="采购咨询结果"]').text()).toContain(policyQuote);

  await button("重新读取").trigger("click");
  await flushPromises();
  expect(location.hash).toBe(threadHash);
  expect(paths().filter((path) => path === detailPath)).toHaveLength(2);
  expect(app!.get('[aria-label="已保存采购草稿"]').text()).toContain("¥200.00");
  await button("编辑草稿").trigger("click");
  await flushPromises();
  const form = app!.get('[aria-label="采购方案编辑"]');
  expect(form.findAll("fieldset")).toHaveLength(1);
  expect(form.get<HTMLSelectElement>('[aria-label="选择商品"]').element.value).toBe("ci-seat");
  expect(form.get<HTMLInputElement>('input[type="number"]').element.value).toBe("1");
  expect(form.get<HTMLSelectElement>('[aria-label="确认使用人"]').element.value).toBe("emp");
  expect(form.get<HTMLInputElement>('input:not([type])').element.value).toBe("自动构建验证");
  expect(app!.get('[aria-label="草稿区"]').text()).toContain("未提交");
  expect(app!.find('[role="alert"]').exists()).toBe(false);
  expect(writes()).toEqual(expectedWrites);
});

async function handoffWithPendingCapabilities(server: ReturnType<typeof serve>) {
  await startTwoTurnProcurement();
  const detached = server.holdNextCapabilities();
  await vi.advanceTimersByTimeAsync(15_000);
  server.pollIdentity.resolve(json(identity()));
  await flushPromises();
  expect(detached.signal?.aborted).toBe(false);
  expect(app!.get("#main-content").attributes("aria-busy")).toBe("true");

  server.lastTurn.resolve(json({ version: 2 }));
  await flushPromises();
  expect(location.hash).toBe(threadHash);
  expect(detached.signal?.aborted).toBe(false);
  expect(app!.get("#main-content").attributes("aria-busy")).toBe("false");
  return detached;
}

it.each(["200", "401", "TypeError"] as const)(
  "ignores a detached capabilities %s without releasing a newer foreground refresh",
  async (outcome) => {
    const server = serve({ withRequest: true });
    const detached = await handoffWithPendingCapabilities(server);
    server.finishThreadIdentity();
    await flushPromises();
    expect(detached.signal?.aborted).toBe(false);
    expect(server.paths()).toContain(detailPath);
    expect(app!.get(".app-shell").attributes("data-capabilities-state")).toBe("ready");
    expect(app!.get('[aria-label="采购咨询结果"]').text()).toContain(policyQuote);

    await button("我的事项").trigger("click");
    await flushPromises();
    const requestsHash = "#/workspace/requests";
    expect(location.hash).toBe(requestsHash);
    expect(app!.findAll(".request-item")).toHaveLength(1);
    const foreground = server.holdNextCapabilities();
    await button("刷新").trigger("click");
    await flushPromises();
    expect(foreground.signal?.aborted).toBe(false);
    expect(detached.signal?.aborted).toBe(false);
    expect(app!.get("#main-content").attributes("aria-busy")).toBe("true");

    const before = server.paths();
    if (outcome === "200") detached.resolve(json(capabilityFixture({ can_review_requests: true })));
    else if (outcome === "401") detached.resolve(json({ detail: "invalid_or_missing_credentials" }, 401));
    else detached.reject(new TypeError("late capabilities failure"));
    await flushPromises();
    expect(server.paths()).toEqual(before);
    expect(location.hash).toBe(requestsHash);
    expect(app!.get(".account strong").text()).toBe(firstAccount);
    expect(app!.get("#main-content").attributes("aria-busy")).toBe("true");
    expect(app!.get(".app-shell").attributes("data-capabilities-state")).toBe("loading");
    expect(app!.findAll(".request-item")).toHaveLength(1);
    expect(app!.find('[role="alert"]').exists()).toBe(false);

    foreground.resolve(currentCapabilities());
    await flushPromises();
    expect(app!.get("#main-content").attributes("aria-busy")).toBe("false");
    expect(app!.get(".app-shell").attributes("data-capabilities-state")).toBe("ready");
    expect(app!.findAll(".request-item")).toHaveLength(1);
    expect(server.writes()).toEqual(expectedWrites);
  },
);

it.each(["logout", "unmount", "401", "subject_inactive"] as const)(
  "aborts detached capabilities immediately on %s",
  async (event) => {
    const server = serve();
    const detached = await handoffWithPendingCapabilities(server);
    const active = server.holdNextCapabilities();
    server.finishThreadIdentity();
    await flushPromises();
    expect(active.signal?.aborted).toBe(false);
    expect(detached.signal?.aborted).toBe(false);

    if (event === "logout") await app!.get(".account-exit").trigger("click");
    else if (event === "unmount") {
      app!.unmount();
      app = undefined;
    } else {
      active.resolve(json({ detail: event === "401" ? "invalid_or_missing_credentials" : event }, event === "401" ? 401 : 403));
      await flushPromises();
    }
    expect(detached.signal?.aborted).toBe(true);
    expect(active.signal?.aborted).toBe(true);
    if (event !== "unmount") {
      expect(app!.find(".login-card").exists()).toBe(true);
      expect(location.hash).toBe("");
    }
    const before = server.paths();
    detached.resolve(json({ detail: "invalid_or_missing_credentials" }, 401));
    active.resolve(currentCapabilities());
    await flushPromises();
    expect(server.paths()).toEqual(before);
  },
);

it("does not mount the old thread if handoff revalidation discovers a different identity", async () => {
  const { lastTurn, pollIdentity, finishThreadIdentity, paths, writes } = serve();
  await startTwoTurnProcurement();
  await vi.advanceTimersByTimeAsync(15_000);
  lastTurn.resolve(json({ version: 2 }));
  await flushPromises();
  expect(location.hash).toBe(threadHash);
  finishThreadIdentity("reviewer");
  await flushPromises();
  pollIdentity.resolve(json(identity()));
  await flushPromises();
  expect(location.hash).toBe(entryHash);
  expect(app!.get(".account strong").text()).toBe("reviewer");
  expect(paths()).not.toContain(detailPath);
  expect(app!.find('[aria-label="采购咨询结果"]').exists()).toBe(false);
  expect(app!.find('[role="alert"]').exists()).toBe(false);
  expect(writes()).toEqual(expectedWrites);
});

it("ignores the previous account's final turn after logout and login", async () => {
  const { lastTurn, paths, writes } = serve();
  await startTwoTurnProcurement();
  const entry = app!.getComponent(AssistantConversation);
  await app!.get(".account-exit").trigger("click");
  await login("reviewer");
  lastTurn.resolve(json({ version: 2 }));
  await flushPromises();
  expect(entry.emitted("select")).toBeUndefined();
  expect(location.hash).toBe(entryHash);
  expect(paths()).not.toContain(detailPath);
  expect(app!.find('[aria-label="采购咨询结果"]').exists()).toBe(false);
  expect(app!.find('[role="alert"]').exists()).toBe(false);
  expect(writes()).toEqual(expectedWrites);
});

it("does not overwrite a new hash while its hashchange is still pending", async () => {
  const { lastTurn, pollIdentity, paths } = serve();
  await startTwoTurnProcurement();
  const entry = app!.getComponent(AssistantConversation);
  await vi.advanceTimersByTimeAsync(15_000);
  const newHash = "#/workspace/requests";
  // Separate the browser's URL update from delivery of the hashchange event.
  history.replaceState(null, "", newHash);
  lastTurn.resolve(json({ version: 2 }));
  await flushPromises();
  expect(entry.emitted("select")).toEqual([[sid]]);
  expect(location.hash).toBe(newHash);
  window.dispatchEvent(new HashChangeEvent("hashchange"));
  pollIdentity.resolve(json(identity()));
  await flushPromises();
  expect(location.hash).toBe(newHash);
  expect(paths()).not.toContain(detailPath);
});
