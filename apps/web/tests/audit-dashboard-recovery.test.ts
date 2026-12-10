import { flushPromises, mount, type VueWrapper } from "@vue/test-utils";
import { afterEach, expect, it, vi } from "vitest";
import EvalApp from "../src/EvalApp.vue";
import TraceApp from "../src/TraceApp.vue";

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => { resolve = done; });
  return { promise, resolve };
}
const json = (body: unknown, status = 200) => ({
  ok: status === 200, status, json: async () => body,
});
const button = (w: VueWrapper, text: string) =>
  w.findAll("button").find((b) => b.text() === text)!;
const connectButton = (w: VueWrapper) => button(w, "连接 / 切换身份");
async function enter(w: VueWrapper, token: string) {
  await w.get("input[type=password]").setValue(token);
  await w.get("form").trigger("submit");
  await flushPromises();
}
afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

const summary = (name: string) => ({
  runs: [{ file: `${name}-run`, gate: { passed: true, checks: {}, metrics: { pass5: 0.87 } } }],
  baselines: [{ file: `${name}-baseline` }],
});
it("退出可取消评测连接，旧 summary 不释放新连接的锁或恢复旧结果", async () => {
  const old = deferred<ReturnType<typeof json>>();
  const next = deferred<ReturnType<typeof json>>();
  const fetch = vi.fn().mockReturnValueOnce(old.promise).mockReturnValueOnce(next.promise);
  vi.stubGlobal("fetch", fetch);
  const w = mount(EvalApp);
  try {
    await enter(w, "A");
    expect(w.get('[role="status"]').text()).toContain("正在读取");
    await button(w, "退出").trigger("click");
    expect(w.find('[role="status"]').exists()).toBe(false);
    await w.get("#eval-token").setValue("B");
    expect(connectButton(w).attributes("disabled")).toBeUndefined();
    await enter(w, "B");
    old.resolve(json(summary("old")));
    await flushPromises();
    expect(w.text()).not.toContain("old-run");
    expect(w.find('[role="status"]').exists()).toBe(true);
    next.resolve(json(summary("new")));
    await flushPromises();
    expect(w.text()).toContain("new-run");
    expect(w.find('[role="status"]').exists()).toBe(false);
    expect(fetch.mock.calls.map(([, init]) => init.headers.Authorization)).toEqual([
      "Bearer A",
      "Bearer B",
    ]);
  } finally { w.unmount(); }
});

it.each([401, 403])("评测切身份立即隐去旧结果，新身份 %s 不恢复旧指标", async (status) => {
  const denied = deferred<ReturnType<typeof json>>();
  vi.stubGlobal("fetch", vi.fn()
    .mockResolvedValueOnce(json(summary("private")))
    .mockReturnValueOnce(denied.promise)
    .mockResolvedValueOnce(json(summary("restored"))));
  const w = mount(EvalApp);
  try {
    await enter(w, "A");
    expect(w.text()).toContain("private-run");
    expect(w.text()).toContain("87.0%");
    await enter(w, "B");
    expect(w.findAll(".eval-run")).toHaveLength(0);
    expect(w.text()).not.toContain("87.0%");
    expect(button(w, "退出").exists()).toBe(true);
    denied.resolve(json({}, status));
    await flushPromises();
    expect(w.find(".eval-detail").exists()).toBe(false);
    expect(w.text()).not.toContain("private-baseline");
    await enter(w, "C");
    expect(w.text()).toContain("restored-run");
  } finally { w.unmount(); }
});

function trace(name: string) {
  return { trace_id: name, request_id: null, created_at: "2026-10-25", span_count: 3 };
}
const a = trace("trace-A"), b = trace("trace-B");
const list = (...items: ReturnType<typeof trace>[]) => json({ enabled: true, items });
const detail = (row: ReturnType<typeof trace>) => json({
  ...row,
  frames: [0, 1, 2].map((i) => ({
    span_id: `${row.trace_id}-${i}`, name: `Step ${i}`, status: "ok",
    started_at: row.created_at, duration_ms: 1, input: {}, output: {}, attributes: {},
  })),
  metrics: { active_ms: 2, wall_ms: 3, error_count: 0, unfinished_count: 0,
    model_calls: 0, input_tokens: null, output_tokens: null, cost_usd: null },
});
async function open(w: VueWrapper, row: ReturnType<typeof trace>) {
  await w.findAll(".trace-item").find((item) => item.text().includes(row.trace_id))!.trigger("click");
  await flushPromises();
}

it.each([404, 401])("旧追踪轮询 %s 的迟到错误体不清新详情、列表或播放", async (status) => {
  vi.useFakeTimers();
  const oldBody = deferred<unknown>();
  const readOldBody = vi.fn(() => oldBody.promise);
  const fetch = vi.fn()
    .mockResolvedValueOnce(list(a, b))
    .mockResolvedValueOnce(detail(a))
    .mockResolvedValueOnce({ ok: false, status, json: readOldBody });
  if (status === 401) fetch.mockResolvedValueOnce(list(b));
  fetch.mockResolvedValueOnce(detail(b));
  vi.stubGlobal("fetch", fetch);
  const w = mount(TraceApp);
  try {
    await enter(w, "A");
    await open(w, a);
    await vi.advanceTimersByTimeAsync(5000);
    expect(readOldBody).toHaveBeenCalledTimes(1);
    if (status === 401) await enter(w, "B");
    await open(w, b);
    await button(w, "播放").trigger("click");
    oldBody.resolve({ detail: status === 401 ? "invalid_or_missing_credentials" : "trace_not_found" });
    await flushPromises();
    expect(w.get(".trace-detail").text()).toContain(b.trace_id);
    expect(w.findAll(".trace-item")).toHaveLength(status === 404 ? 2 : 1);
    expect(button(w, "暂停").exists()).toBe(true);
    expect(button(w, "退出").exists()).toBe(true);
    expect(w.find('[role="alert"]').exists()).toBe(false);
  } finally { w.unmount(); }
});

it.each(["open", "poll"])("当前 trace 404 (%s) 重新授权读取列表，消失项不会返显", async (from) => {
  vi.useFakeTimers();
  const reloaded = deferred<ReturnType<typeof list>>();
  const fetch = vi.fn().mockResolvedValueOnce(list(a, b));
  if (from === "poll") fetch.mockResolvedValueOnce(detail(a));
  fetch.mockResolvedValueOnce(json({ detail: "trace_not_found" }, 404))
    .mockReturnValueOnce(reloaded.promise)
    .mockResolvedValue(detail(b));
  vi.stubGlobal("fetch", fetch);
  const w = mount(TraceApp);
  try {
    await enter(w, "same");
    await open(w, a);
    if (from === "poll") await vi.advanceTimersByTimeAsync(5000);
    await flushPromises();
    expect(w.findAll(".trace-item")).toHaveLength(0);
    expect(w.text()).not.toContain(a.trace_id);
    expect(fetch).toHaveBeenLastCalledWith("/v1/traces", expect.objectContaining({ headers: { Authorization: "Bearer same" } }));
    reloaded.resolve(list(b));
    await flushPromises();
    expect(w.findAll(".trace-item")).toHaveLength(1);
    expect(w.text()).not.toContain(a.trace_id);
    await open(w, b);
    expect(w.get(".trace-detail").text()).toContain(b.trace_id);
    await vi.advanceTimersByTimeAsync(5000);
    expect(fetch).toHaveBeenLastCalledWith(`/v1/traces/${b.trace_id}`, expect.anything());
  } finally { w.unmount(); }
});
