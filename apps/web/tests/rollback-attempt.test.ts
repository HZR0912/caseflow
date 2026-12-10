import { flushPromises, mount, type VueWrapper } from "@vue/test-utils";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import ProcurementPanel from "../src/ProcurementPanel.vue";
import { procurementWorkspacePath, workspaceAttemptSlot, type WorkspaceSubmitAttempt } from "../src/procurement-workspace-draft";
import { ApiError } from "../src/session";

const sid = "a8ad683a-d6b3-42e8-bb42-235bb22f78cc";
const nextSid = "593a7175-d98a-4c70-b957-7123fcbe7b5f";
const identity = { tenant: "test", id: "employee" };
const path = procurementWorkspacePath(sid);
const slot = workspaceAttemptSlot(identity.tenant, identity.id, sid)!;
const submit = `${path}/submit`;
const lookup = `${submit}/lookup`;
const draft = {
  lines: [{ item_id: "ci", quantity: 2, assignee_ids: ["employee"] }],
  purpose: "Build pipeline",
  budget_cents: 5000,
  assignment_intent: "buy_then_assign" as const,
};
const multiDraft = {
  ...draft,
  assignment_intent: "assign_now" as const,
  lines: [{ ...draft.lines[0], quantity: 1, reuse: true }, { ...draft.lines[0], item_id: "editor", quantity: 1 }],
};
const saved = { version: 4, draft, request_ref: null };
const result = { version: 5, draft: null, request_ref: { kind: "approval", id: "original-approval" } };
const quote = { quote: "signed-ci", quote_id: "ci-one", item_id: "ci", quantity: 2, total_cents: 2000 };
const multiQuote = {
  lines: [
    { item_id: "ci", quantity: 1, reuse: 1, purchase: 0, quote: null },
    { item_id: "editor", quantity: 1, reuse: 0, purchase: 1, quote: { ...quote, quote: "signed-editor", item_id: "editor", quantity: 1 } },
  ],
  total_cents: 2000,
  allocation_digest: "a".repeat(64),
};
const baseBody = { expected_version: 4, expected_total_cents: 2000, exception_reason: "Original explanation" };
const singleBody = { ...baseBody, draft, quote: quote.quote };
const multiBody = { ...baseBody, draft: multiDraft, quotes: [null, "signed-editor"], allocation_digest: multiQuote.allocation_digest };
const original: WorkspaceSubmitAttempt = { key: "92766888-dce9-4533-9e65-e7016a50d32f", body: singleBody };
const notCommitted = "assistant_procurement_workspace_submit_not_committed";
const keyConflict = "assistant_procurement_workspace_submit_key_conflict";
const apiError = (status: number, code: string) => new ApiError(code, status, code);
const fail = (status: number, code: string) => () => { throw apiError(status, code); };
const stored = (attempt = original) => JSON.stringify(attempt);
const routes = {
  "GET /v1/procurement/capabilities": { can_create: true },
  "GET /v1/procurement/catalog": { items: [{ item_id: "ci", name: "CI" }, { item_id: "editor", name: "Editor" }] },
  "GET /v1/procurement/people": { items: [{ id: "employee", department_id: "eng" }], department_id: "eng" },
  "GET /v1/procurement/threshold": { threshold_cents: 500000 },
  "GET /v1/procurement/available-licenses": { items: [] },
  "GET /v1/procurement/requests": { items: [] },
  [`GET /v1/approval-requests/${result.request_ref.id}`]: { id: result.request_ref.id, status: "awaiting_approval" },
  [`GET /v1/procurement/requests/${result.request_ref.id}/manual-reviews`]: { items: [] },
  [`GET ${path}`]: saved,
  [`GET ${procurementWorkspacePath(nextSid)}`]: saved,
  [`POST ${path}/quote`]: quote,
};
let view: VueWrapper | undefined;
beforeEach(() => sessionStorage.clear());
afterEach(() => {
  view?.unmount();
  view = undefined;
  vi.restoreAllMocks();
  sessionStorage.clear();
});

function open(overrides: Record<string, unknown> = {}, actor: Partial<typeof identity> = identity) {
  const replies = { ...routes, ...overrides } as Record<string, unknown>;
  const api = vi.fn(async (url: string, init?: RequestInit) => {
    const key = `${init?.method ?? "GET"} ${url}`;
    if (!(key in replies)) throw new Error(`Unexpected ${key}`);
    const value = replies[key];
    return typeof value === "function" ? value(init) : value;
  });
  view = mount(ProcurementPanel, { props: { api, identity: actor, conversationId: sid } });
  return api;
}
function button(label: string) {
  return view!.findAll("button").find((b) => b.text() === label);
}
async function click(label: string) {
  const target = button(label);
  expect(target?.exists(), label).toBe(true);
  expect(target!.attributes("disabled"), label).toBeUndefined();
  await target!.trigger("click");
  await flushPromises();
}
async function confirmQuote() {
  await flushPromises();
  const explanation = view!.findAll("label").find((label) => label.text().includes("重复采购或团队超额的业务增量说明"))!;
  await explanation.get("textarea").setValue(baseBody.exception_reason);
  await click("获取可信报价");
  expect(button("确认报价并提交")!.attributes("disabled")).toBeUndefined();
  await view!.get("form").trigger("submit");
  await flushPromises();
}
function remount() {
  view!.unmount();
  view = undefined;
}
function expectFenced() {
  expect(button("刷新并核对")).toBeDefined();
  expect(button("重试原提交")).toBeUndefined();
  for (const name of ["获取可信报价", "保存并返回", "确认报价并提交"]) {
    const target = button(name);
    if (target) expect(target.attributes("disabled"), name).toBeDefined();
  }
}

it.each([false, true])("persists only the exact Submit envelope before sending and restores a committed request (multiline: %s)", async (multi) => {
  let sent: RequestInit | undefined;
  const api = open({
    [`GET ${path}`]: multi ? { ...saved, draft: multiDraft, structured: true } : saved,
    [`POST ${path}/quote`]: multi ? multiQuote : quote,
    [`POST ${submit}`]: (init: RequestInit) => {
      sent = init;
      const key = new Headers(init.headers).get("Idempotency-Key");
      const raw = sessionStorage.getItem(slot)!;
      expect(key).toMatch(/^[a-f0-9-]{36}$/);
      expect(JSON.parse(raw)).toEqual({ key, body: multi ? multiBody : singleBody });
      expect(raw).not.toMatch(/Authorization|RequestInit|Bearer|token|\/v1\//i);
      expect(init.body).toBe(JSON.stringify(JSON.parse(raw).body));
      return new Promise(() => {}); // Server committed, but the tab is reloaded before the response arrives.
    },
  });
  await confirmQuote();
  expect(sent).toBeDefined();
  expect(api.mock.calls.filter(([url]) => url === submit)).toHaveLength(1);
  expect(button("重试原提交")).toBeUndefined();
  remount();

  let finishLookup!: (value: typeof result) => void;
  const fresh = open({
    [`POST ${lookup}`]: () => new Promise<typeof result>((done) => { finishLookup = done; }),
    [`GET ${path}`]: { ...result, request_ref: { kind: "approval", id: "a-different-application" } },
  });
  await flushPromises();
  expect(fresh).toHaveBeenCalledWith(lookup, sent);
  expect(fresh).not.toHaveBeenCalledWith(path);
  expectFenced();
  expect(view!.text()).not.toContain("a-different-application");
  expect(sessionStorage.getItem(slot)).not.toBeNull();
  finishLookup(result);
  await flushPromises();
  expect(view!.text()).toContain("原申请编号 original-approval");
  expect(fresh).toHaveBeenCalledWith("/v1/approval-requests/original-approval");
  expect(fresh.mock.calls.filter(([url]) => url === submit)).toHaveLength(0);
  expect(sessionStorage.getItem(slot)).toBeNull();
});

it("shows the verified original but retains the fence if the browser cannot clear the slot", async () => {
  sessionStorage.setItem(slot, stored());
  const removeItem = Storage.prototype.removeItem;
  const remove = vi.spyOn(Storage.prototype, "removeItem").mockImplementation(function (this: Storage, key) {
    if (key === slot) throw new DOMException("Storage unavailable", "SecurityError");
    removeItem.call(this, key);
  });
  const api = open({ [`POST ${lookup}`]: result });
  await flushPromises();
  expect(view!.text()).toContain("原申请编号 original-approval");
  expectFenced();
  expect(api.mock.calls.filter(([url]) => url === submit)).toHaveLength(0);
  expect(sessionStorage.getItem(slot)).toBe(stored());
  remove.mockRestore();
  await click("刷新并核对");
  expect(view!.text()).toContain("原申请编号 original-approval");
  expect(sessionStorage.getItem(slot)).toBeNull();
});

it("permits only an explicit same-key same-body retry after the exact 404", async () => {
  sessionStorage.setItem(slot, stored());
  const api = open({
    [`POST ${lookup}`]: fail(404, notCommitted),
    [`POST ${submit}`]: () => {
      expect(sessionStorage.getItem(slot)).toBe(stored());
      return result;
    },
  });
  await flushPromises();
  expect(api.mock.calls.filter(([url]) => url === submit)).toHaveLength(0);
  expect(api).not.toHaveBeenCalledWith(path);
  expect(sessionStorage.getItem(slot)).toBe(stored());
  await click("重试原提交");
  const init = { method: "POST", body: JSON.stringify(original.body), headers: { "Content-Type": "application/json", "Idempotency-Key": original.key } };
  expect(api.mock.calls.filter(([url]) => url === lookup || url === submit)).toEqual([[lookup, init], [submit, init]]);
  expect(view!.text()).toContain("原申请编号 original-approval");
  expect(sessionStorage.getItem(slot)).toBeNull();
});

it.each([
  ["key conflict", fail(409, keyConflict)],
  ["right code on wrong status", fail(409, notCommitted)],
  ["other 404", fail(404, "not_found")],
  ["unknown 422", fail(422, "unknown_validation")],
  ["lookup timeout", () => { throw new DOMException("Timed out", "TimeoutError"); }],
  ["malformed success", { ...result, request_ref: { kind: "approval", id: "" } }],
])("keeps the original envelope and fences writes after %s", async (_label, reply) => {
  sessionStorage.setItem(slot, stored());
  const api = open({ [`POST ${lookup}`]: reply });
  await flushPromises();
  expectFenced();
  await click("刷新并核对");
  expectFenced();
  expect(api.mock.calls.filter(([, init]) => init?.method).map(([url]) => url)).toEqual([lookup, lookup]);
  expect(api).not.toHaveBeenCalledWith(path);
  expect(sessionStorage.getItem(slot)).toBe(stored());
});

it.each([
  "bad JSON",
  JSON.stringify({ ...original, headers: { Authorization: "Bearer stale" } }),
  JSON.stringify({ ...original, body: { ...original.body, quote: undefined } }),
  JSON.stringify({ ...original, body: { ...multiBody, quotes: [null] } }),
])("keeps a malformed envelope fenced without looking it up (%s)", async (raw) => {
  sessionStorage.setItem(slot, raw);
  const api = open();
  await flushPromises();
  expectFenced();
  await click("刷新并核对");
  expectFenced();
  expect(view!.get('[role="alert"]').text()).toContain("原提交记录已损坏");
  expect(api.mock.calls.some(([url]) => url.startsWith(path))).toBe(false);
  expect(sessionStorage.getItem(slot)).toBe(raw);
});

it.each([false, true])("does not send when sessionStorage.setItem fails (manual retry: %s)", async (retry) => {
  if (retry) sessionStorage.setItem(slot, stored());
  const setItem = Storage.prototype.setItem;
  const write = vi.spyOn(Storage.prototype, "setItem").mockImplementation(function (this: Storage, key, value) {
    if (key === slot) throw new DOMException("Disk full", "QuotaExceededError");
    setItem.call(this, key, value);
  });
  const api = open({ [`POST ${lookup}`]: fail(404, notCommitted) });
  await flushPromises();
  if (retry) await click("重试原提交");
  else await confirmQuote();
  expect(write.mock.calls.some(([key]) => key === slot)).toBe(true);
  expect(api.mock.calls.some(([url]) => url === submit)).toBe(false);
  expect(view!.get('[role="alert"]').text()).toContain("未发送请求");
  expectFenced();
  expect(sessionStorage.getItem(slot)).toBe(retry ? stored() : null);
});

it("refuses to overwrite another envelope if the slot changes after lookup", async () => {
  sessionStorage.setItem(slot, stored());
  const api = open({ [`POST ${lookup}`]: fail(404, notCommitted) });
  await flushPromises();
  const replacement = { ...original, key: "fcdd44af-3247-40d1-83a2-ab8df23b3b80" };
  sessionStorage.setItem(slot, stored(replacement));
  await click("重试原提交");
  expect(api.mock.calls.some(([url]) => url === submit)).toBe(false);
  expect(sessionStorage.getItem(slot)).toBe(stored(replacement));
  expectFenced();
});

it("clears a confirmed first-send pre-write refusal, but not an unknown 4xx", async () => {
  const refusal = "procurement_quote_changed_or_expired";
  let calls = 0;
  const api = open({ [`POST ${submit}`]: () => {
    expect(sessionStorage.getItem(slot)).not.toBeNull();
    if (++calls === 1) throw apiError(409, refusal);
    throw apiError(422, "unknown_refusal");
  } });
  await confirmQuote();
  expect(sessionStorage.getItem(slot)).toBeNull();
  expect(view!.get('[role="alert"]').text()).toContain(refusal);
  expect(button("获取可信报价")!.attributes("disabled")).toBeUndefined();
  expect(button("确认报价并提交")!.attributes("disabled")).toBeDefined();
  await confirmQuote();
  expect(sessionStorage.getItem(slot)).not.toBeNull();
  expect(api.mock.calls.filter(([url]) => url === lookup)).toHaveLength(0);
  expect(api.mock.calls.filter(([url]) => url === submit)).toHaveLength(2);
  expectFenced();
});

it.each([
  ["tenant", { identity: { ...identity, tenant: "other" } }],
  ["actor", { identity: { ...identity, id: "other" } }],
  ["conversation", { conversationId: nextSid }],
] as const)("ignores a late verified receipt after switching %s and never deletes either slot", async (_label, props) => {
  const otherIdentity = "identity" in props ? props.identity : identity;
  const otherSid = "conversationId" in props ? props.conversationId : sid;
  const otherSlot = workspaceAttemptSlot(otherIdentity.tenant, otherIdentity.id, otherSid)!;
  const other = { ...original, key: "d70df47d-1132-4b3f-a68a-bbc0323b6cf8" };
  sessionStorage.setItem(slot, stored());
  sessionStorage.setItem(otherSlot, stored(other));
  let finishOld!: (value: typeof result) => void;
  const otherLookup = `${procurementWorkspacePath(otherSid)}/submit/lookup`;
  const reply = (init: RequestInit) => {
    if (new Headers(init.headers).get("Idempotency-Key") === original.key) {
      return new Promise<typeof result>((done) => { finishOld = done; });
    }
    throw apiError(404, notCommitted);
  };
  const api = open({ [`POST ${lookup}`]: reply, [`POST ${otherLookup}`]: reply });
  await flushPromises();
  expect(finishOld).toBeDefined();
  await view!.setProps(props);
  await flushPromises();
  expect(button("重试原提交")).toBeDefined();
  finishOld(result);
  await flushPromises();
  expect(view!.text()).not.toContain("original-approval");
  expect(api).not.toHaveBeenCalledWith("/v1/approval-requests/original-approval");
  expect(api.mock.calls.filter(([, init]) => init?.method === "POST").map(([url, init]) => [url, new Headers(init?.headers).get("Idempotency-Key")]))
    .toEqual([[lookup, original.key], [otherLookup, other.key]]);
  expect(sessionStorage.getItem(slot)).toBe(stored());
  expect(sessionStorage.getItem(otherSlot)).toBe(stored(other));
});

it("does not read the attempt when capability is denied or identity is incomplete", async () => {
  sessionStorage.setItem(slot, stored());
  const read = vi.spyOn(Storage.prototype, "getItem");
  const denied = open({ "GET /v1/procurement/capabilities": { can_create: false } });
  await flushPromises();
  expect(denied.mock.calls.some(([url]) => url.startsWith(path))).toBe(false);
  remount();
  const incomplete = open({}, { tenant: "test" });
  await flushPromises();
  expect(incomplete.mock.calls.some(([url]) => url.startsWith(path))).toBe(false);
  expect(read).not.toHaveBeenCalledWith(slot);
  expectFenced();
});
