import { flushPromises, mount } from "@vue/test-utils";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import App from "../src/App.vue";
import AssistantConversation from "../src/AssistantConversation.vue";
import { token } from "../src/session";
import { capabilityFixture, employeeBusinesses } from "./capability-fixture";

const requests = "/v1/approval-requests";
const capabilities = "/v1/workspace/capabilities";
const intake = "/v1/assistant/procurement-intake";
const conversations = "/v1/assistant/conversations";
const sid = "00000000-0000-4000-8000-000000000099";
const detail = `${conversations}/${sid}`;
const turns = `${detail}/turns`;
const entryHash = "#/assistant";
const threadHash = `${entryHash}/${sid}`;
const workspaceHash = "#/workspace/requests";
const contents = ["请给 emp 采购一席 ci-seat，预算不超过 200 元。", "自动构建验证"];
const requirement = { intent: "procurement_start", lines: [{ item_id: "ci-seat", quantity: 1 }], purpose: contents[1] };
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });
function deferred() {
  let resolve!: (response: Response) => void;
  const promise = new Promise<Response>(finish => { resolve = finish; });
  return { promise, resolve };
}
let app: ReturnType<typeof mount>;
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
  app.unmount();
  token.value = priorToken;
  history.replaceState(null, "", priorUrl);
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

function serve({ intakeReplies, modelAvailable = true }: { intakeReplies?: unknown[]; modelAvailable?: boolean } = {}) {
  const create = deferred(), first = deferred(), second = deferred(), read = deferred();
  const pollCapabilities = deferred();
  let actor = "lead", poll = false, changed = false, pollStarted = false;
  let intakeCount = 0, createCount = 0, turnCount = 0;
  let createKey = "";
  const rows = new Map<string, { turn_key: string; content: string; version: number; role: string }>();
  const writes: { path: string; body: string; key: string | null; actor: string }[] = [];
  const detailReads: string[] = [];
  const fetch = vi.fn(async (path: string, init: RequestInit) => {
    const headers = new Headers(init.headers);
    const credential = headers.get("Authorization")!.slice(7);
    if (path === `${requests}/identity`) return json({ id: actor, tenant: "test", department_id: "eng", role: "manager" });
    if (path === capabilities) {
      if (poll) {
        poll = false;
        pollStarted = true;
        return pollCapabilities.promise;
      }
      return readCapabilities(changed);
    }
    if (path === requests) return json({ items: [] });
    if (init.method === "POST") {
      writes.push({ path, body: String(init.body), key: headers.get("Idempotency-Key"), actor: credential });
      if (path === intake) {
        if (intakeReplies) {
          expect(intakeCount).toBeLessThan(intakeReplies.length);
          return json(intakeReplies[intakeCount++]);
        }
        if (++intakeCount === 1) return json({ intent: "procurement_start", status: "clarify", action: "clarify", intake_key: "round-1", ask: { type: "purpose", question: "采购用途是什么？" } });
        return json({ intent: "procurement_start", status: "ready", action: "start_procurement", intake_key: "round-2", requirement });
      }
      if (path === conversations) {
        if (++createCount === 1) {
          createKey = headers.get("Idempotency-Key")!;
          return create.promise;
        }
        expect(headers.get("Idempotency-Key")).toBe(createKey);
        return json({ id: sid, version: 0, replayed: true });
      }
      if (path === turns) {
        const { turn_key, content, expected_version } = JSON.parse(String(init.body));
        if (!rows.has(turn_key)) {
          expect(expected_version).toBe(rows.size);
          rows.set(turn_key, { turn_key, content, role: "user", version: rows.size + 1 });
        }
        if (++turnCount === 1) return first.promise;
        if (turnCount === 2) return second.promise;
        return json({ version: rows.get(turn_key)!.version, replayed: true });
      }
    }
    if (path === conversations) return json({ items: [], assistant_model: { available: modelAvailable } });
    if (path === detail) {
      detailReads.push(location.hash);
      return read.promise;
    }
    if (path === `${detail}/events` || path === `${detail}/unfinished`) return json({ items: [] });
    if (path === `${detail}/procurement-options`) return json({ catalog: [], people: [], licenses: [], requests: [] });
    if (path === `${detail}/procurement-workspace`) return json({ version: rows.size, draft: null, request_ref: null });
    throw new Error(`unexpected request ${init.method ?? "GET"} ${path}`);
  });
  function readCapabilities(canReview: boolean) {
    return json(capabilityFixture({ recommended_view: "assistant", businesses: employeeBusinesses, can_review_requests: canReview }));
  }
  vi.stubGlobal("fetch", fetch);
  app = mount(App, { attachTo: document.body });
  return {
    create, first, second, writes, detailReads,
    resolveDetail() {
      read.resolve(json({ id: sid, version: rows.size, business_type: "procurement", turns: [...rows.values()], proposals: [], submissions: [], expires_at: "2099-01-01T00:00:00Z" }));
    },
    async startPoll() {
      poll = true;
      await vi.advanceTimersByTimeAsync(15_000);
      expect(app.get("#main-content").attributes("aria-busy")).toBe("true");
      expect(pollStarted).toBe(true);
    },
    finishPoll() {
      changed = true;
      pollCapabilities.resolve(readCapabilities(true));
    },
    switchActor() { actor = "other"; },
  };
}

async function loginEntry() {
  await app.get("#credential").setValue("lead");
  await app.get(".login-card").trigger("submit");
  await flushPromises();
}
async function submitEntry(text: string) {
  await app.get(".start textarea").setValue(text);
  await app.get(".start form").trigger("submit");
  await flushPromises();
}
async function sendEntry() {
  await loginEntry();
  for (const text of contents) await submitEntry(text);
  return app.getComponent(AssistantConversation);
}
const byLabel = (name: string) => app.findAll("button").find(button => button.text() === name)!;

it("keeps unhandled procurement messages out of the draft and clarification context", async () => {
  const notHandled = { intent: "none", status: "not_handled", requirement: {}, ask: null };
  const server = serve({ modelAvailable: false, intakeReplies: [
    notHandled,
    notHandled,
    { intent: "procurement_start", status: "clarify", intake_key: "clarify-1" },
    { ...notHandled, status: "ready", intake_key: "ignored", requirement },
    { intent: "procurement_start", status: "ready", requirement: {} },
  ] });
  const negative = ["我没有要申请购买 ci-seat 3 席。", "不用帮我买两席 ci-seat"];
  const clarify = "我需要采购席位";
  const ignored = "还是不用购买席位";
  const next = "请办理两席";
  const fallback = "请明确要办理的采购需求，说明要采购的商品和数量。";
  const latest = () => app.get('.start [data-latest] [role="status"]').text();
  await loginEntry();
  for (const text of negative) {
    await submitEntry(text);
    expect(latest()).toBe(fallback);
  }
  await submitEntry(clarify);
  expect(latest()).toBe("请说明要采购哪款商品、需要几席？");
  await submitEntry(ignored);
  expect(latest()).toBe(fallback);
  await submitEntry(next);
  expect(latest()).toBe("请明确要采购的商品和数量。");

  expect(server.writes.map(w => w.path)).toEqual(Array(5).fill(intake));
  expect(server.writes.map(w => JSON.parse(w.body))).toEqual([
    ...negative.map(content => ({ content, context: [] })),
    { content: clarify, context: [] },
    { content: ignored, context: [clarify], intake_key: "clarify-1" },
    { content: next, context: [clarify], intake_key: "clarify-1" },
  ]);
  expect(server.detailReads).toEqual([]);
  expect(app.getComponent(AssistantConversation).emitted("select")).toBeUndefined();
  expect(location.hash).toBe(entryHash);
});

it.each(["first", "second"] as const)("settles the created SID when capabilities change before the delayed %s turn receipt", async (phase) => {
  const server = serve();
  const entry = await sendEntry();
  expect(server.writes.map(w => w.path)).toEqual([intake, intake, conversations]);
  server.create.resolve(json({ id: sid, version: 0 }));
  await flushPromises();
  expect(server.writes.at(-1)?.path).toBe(turns);
  if (phase === "second") {
    server.first.resolve(json({ version: 1 }));
    await flushPromises();
    expect(server.writes.filter(w => w.path === turns)).toHaveLength(2);
  }
  await server.startPoll();
  server.finishPoll();
  await flushPromises();
  expect(app.get("#main-content").attributes("aria-busy")).toBe("false");
  expect(entry.emitted("select")).toBeUndefined();
  expect(location.hash).toBe(entryHash);
  expect(server.detailReads).toEqual([]);
  if (phase === "first") {
    server.first.resolve(json({ version: 1 }));
    await flushPromises();
    expect(server.writes.filter(w => w.path === turns)).toHaveLength(2);
  }
  server.second.resolve(json({ version: 2 }));
  await flushPromises();
  expect(entry.emitted("select")).toEqual([[sid]]);
  expect(location.hash).toBe(threadHash);
  expect(server.detailReads).toEqual([threadHash]);
  expect(app.find(`form[data-conversation-id="${sid}"]`).exists()).toBe(false);
  server.resolveDetail();
  await flushPromises();
  expect(app.find(".start textarea").exists()).toBe(false);
  expect(app.get(`form[data-conversation-id="${sid}"] textarea`).isVisible()).toBe(true);
  expect(app.findAll("article.turn.me .say").map(turn => turn.text())).toEqual(contents);
  expect(server.writes.map(w => w.path)).toEqual([intake, intake, conversations, turns, turns]);
});

it("replays a failed bootstrap with the exact original create key and turn bodies", async () => {
  const server = serve();
  const entry = await sendEntry();
  server.create.resolve(json({ id: sid, version: 0 }));
  await flushPromises();
  server.first.resolve(json({ version: 1 }));
  await flushPromises();
  const originalBootstrap = server.writes.slice(2);
  server.second.resolve(json({}, 503));
  await flushPromises();
  expect(location.hash).toBe(entryHash);
  expect(app.get(".start textarea").attributes("disabled")).toBeDefined();
  expect(byLabel("打开已创建会话").exists()).toBe(true);
  await byLabel("重试保存会话").trigger("click");
  await flushPromises();
  server.resolveDetail();
  await flushPromises();
  expect(server.writes.slice(5)).toEqual(originalBootstrap);
  expect(server.writes.map(w => w.path)).toEqual([intake, intake, conversations, turns, turns, conversations, turns, turns]);
  expect(entry.emitted("select")).toEqual([[sid]]);
  expect(app.findAll("article.turn.me .say").map(turn => turn.text())).toEqual(contents);
});

it("replays an uncertain create with the same key before attempting any turns", async () => {
  const server = serve();
  await sendEntry();
  const lost = server.writes.at(-1);
  server.create.resolve(json({}, 503));
  await flushPromises();
  expect(byLabel("打开已创建会话")).toBeUndefined();
  await byLabel("重试保存会话").trigger("click");
  await flushPromises();
  expect(server.writes.map(w => w.path)).toEqual([intake, intake, conversations, conversations, turns]);
  expect(server.writes.at(-2)).toEqual(lost);
  server.first.resolve(json({ version: 1 }));
  server.second.resolve(json({ version: 2 }));
  server.resolveDetail();
  await flushPromises();
  expect(location.hash).toBe(threadHash);
});

it("opens the known SID without creating or retrying writes after a failed turn", async () => {
  const server = serve();
  await sendEntry();
  server.create.resolve(json({ id: sid, version: 0 }));
  await flushPromises();
  server.first.resolve(json({ detail: "assistant_version_conflict_reload_required" }, 409));
  await flushPromises();
  await byLabel("打开已创建会话").trigger("click");
  await flushPromises();
  server.resolveDetail();
  await flushPromises();
  expect(location.hash).toBe(threadHash);
  expect(server.detailReads).toEqual([threadHash]);
  expect(server.writes.map(w => w.path)).toEqual([intake, intake, conversations, turns]);
});

it.each(["identity", "manual hash"] as const)("drops a delayed first turn after a real %s change", async (change) => {
  const server = serve();
  const entry = await sendEntry();
  server.create.resolve(json({ id: sid, version: 0 }));
  await flushPromises();
  if (change === "identity") {
    server.switchActor();
    await server.startPoll();
    server.finishPoll();
    await flushPromises();
    expect(app.get(".account strong").text()).toBe("other");
  } else {
    // The address bar can move before the asynchronous hashchange event.
    history.replaceState(null, "", workspaceHash);
  }
  server.first.resolve(json({ version: 1 }));
  await flushPromises();
  if (change === "manual hash") {
    window.dispatchEvent(new HashChangeEvent("hashchange"));
    await flushPromises();
  }
  expect(entry.emitted("select")).toBeUndefined();
  expect(location.hash).toBe(change === "identity" ? entryHash : workspaceHash);
  expect(server.detailReads).toEqual([]);
  expect(server.writes.map(w => w.path)).toEqual([intake, intake, conversations, turns]);
});
