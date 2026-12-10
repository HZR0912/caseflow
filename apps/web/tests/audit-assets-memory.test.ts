import { flushPromises, mount, type VueWrapper } from "@vue/test-utils";
import { defineComponent, h, ref } from "vue";
import { afterEach, expect, it, vi } from "vitest";
import AssetInventoryPanel from "../src/AssetInventoryPanel.vue";
import MemoryPanel from "../src/MemoryPanel.vue";
import { ApiError } from "../src/session";

const operations = "/v1/assets/operations";
const subjects = "/v1/assets/subjects";
const inventories = "/v1/assets/inventories";
const detail = "/v1/approval-requests/request-once";
const effects = `${operations}/request-once/effects`;
const confirm = "确认并提交双关口自动办理";
const recover = "恢复上次资产申请提交";
const identity = { id: "operator", tenant: "front" };
const storageKey = "caseflow-asset-request:front:operator";
const button = (w: VueWrapper, label: string) => w.findAll("button").find((b) => b.text() === label)!;
async function click(w: VueWrapper, label: string) {
  await button(w, label).trigger("click");
  await flushPromises();
}
function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (error: Error) => void;
  const promise = new Promise<T>((done, fail) => { resolve = done; reject = fail; });
  return { promise, resolve, reject };
}
const visible = (...ids: string[]) => ({ items: ids.map((id) => ({ id, department_id: "dept" })) });
function snapshot(id: string, target = identity.id, version = "v1") {
  const complete = { status: "complete", complete: true, pages: 1, unknown_reasons: [], items: [] };
  return { id, person_id: target, status: "complete", complete: true,
    systems: { identity: complete, ticket: complete, money: complete, code: {
      ...complete,
      items: [["repository", "repo"], ["membership", "member"], ["account", `account-${target}`]].map(([resource_type, local]) => ({
        id: `${resource_type}:${local}`, resource_type, version, facts: { external_id: local },
      })),
    } },
  };
}
async function fill(w: VueWrapper, target = identity.id) {
  await w.get('[aria-label="仓库"]').setValue("repository:repo");
  await w.get('[aria-label="待撤销成员"]').setValue("membership:member");
  await w.get('[aria-label="原账号"]').setValue(`account-${target}`);
  await w.get('[aria-label="接收账号 ID"]').setValue("first-receiver");
}
const confirmation = (digest = "original") => ({ confirmation_digest: digest, auto_confirmation: `signed-${digest}` });
const row = { id: "request-once", status: "awaiting_approval", current_gate: "access", candidate_ids: ["authorized-reviewer"] };
const receipt = { items: [{ receipt_key: "receipt-once", resource_id: "repository:repo", after_version: "v2" }] };
afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  sessionStorage.clear();
});

it.each([503, 403])("盘点 latest %s 后隐藏旧快照，重新授权目录才恢复目标和子操作", async (status) => {
  vi.useFakeTimers();
  let phase = 0;
  const api = vi.fn(async (path: string) => {
    if (path === subjects) return visible(phase === 2 ? "new-target" : identity.id);
    if (path.endsWith("/latest")) {
      if (phase === 1) throw new ApiError("snapshot unavailable", status, status === 403 ? "inventory_scope_changed" : "inventory_policy_unavailable");
      return phase === 2 ? snapshot("new-snapshot", "new-target") : snapshot("private-snapshot");
    }
    if (path === inventories) return snapshot("new-collection", "new-target");
    return confirmation();
  });
  const w = mount(AssetInventoryPanel, { props: { api, identity } });
  try {
    await flushPromises();
    await fill(w);
    await click(w, "核对限定计划");
    expect(button(w, confirm)).toBeDefined();
    phase = 1;
    await vi.advanceTimersByTimeAsync(3000);
    expect(w.text()).not.toContain("private-snapshot");
    expect(w.text()).not.toContain("account-operator");
    expect(button(w, confirm)).toBeUndefined();
    phase = 2;
    await click(w, "刷新已保存快照");
    expect(w.get("select option").text()).toContain("new-target");
    expect(w.text()).toContain("new-snapshot");
    expect(w.text()).not.toContain("account-operator");
    await click(w, "开始只读盘点");
    expect(api).toHaveBeenCalledWith(inventories, expect.objectContaining({ body: JSON.stringify({ person_id: "new-target", page_size: 50 }) }));
    expect(api.mock.calls.filter(([path]) => path === operations)).toHaveLength(0);
  } finally { w.unmount(); }
});

it.each(["null", "collecting", "error"])("单路盘点轮询的迟到 %s 不能覆盖新盘点", async (oldResult) => {
  vi.useFakeTimers();
  const previous = deferred<unknown>();
  const posted = deferred<unknown>();
  let reads = 0;
  const saved = snapshot("complete-new");
  const api = vi.fn(async (path: string) => {
    if (path === subjects) return visible(identity.id);
    if (path === inventories) return posted.promise;
    reads++;
    return reads === 1 ? snapshot("old") : reads === 2 ? previous.promise : saved;
  });
  const w = mount(AssetInventoryPanel, { props: { api, identity } });
  try {
    await flushPromises();
    await vi.advanceTimersByTimeAsync(6000);
    expect(reads).toBe(2);
    await click(w, "开始只读盘点");
    await vi.advanceTimersByTimeAsync(3000);
    expect(reads).toBe(2);
    posted.resolve(saved);
    await flushPromises();
    expect(w.text()).toContain("complete-new");
    if (oldResult === "error") previous.reject(new ApiError("old polling error", 403, "inventory_scope_changed"));
    else previous.resolve(oldResult === "null" ? null : { ...snapshot("old"), status: "collecting" });
    await flushPromises();
    expect(w.text()).toContain("complete-new");
    expect(w.text()).not.toContain("old polling error");
    expect(w.find('[aria-label="仓库"]').exists()).toBe(true);
  } finally { w.unmount(); }
});

it("短暂详情/效果故障保留提交追踪，仅重新 GET，明确失权清敏感投影", async () => {
  vi.useFakeTimers();
  let phase = "detail-503";
  const api = vi.fn(async (path: string) => {
    if (path === subjects) return visible(identity.id);
    if (path.endsWith("/latest")) return snapshot("tracking");
    if (path.endsWith("/preview")) return confirmation();
    if (path === operations) return { id: row.id };
    if (path === detail) {
      if (phase === "detail-503") throw new ApiError("detail unavailable", 503);
      return row;
    }
    if (path === effects) {
      if (phase === "effects-503") throw new Error("connection lost");
      if (phase === "effects-403") throw new ApiError("effect forbidden", 403, "asset_effect_read_forbidden");
      if (phase === "inactive") throw new ApiError("account disabled", 403, "subject_inactive");
      return receipt;
    }
    throw new Error(`unexpected ${path}`);
  });
  const attach = () => mount(AssetInventoryPanel, { props: { api, identity } });
  let w = attach();
  try {
    await flushPromises();
    await fill(w);
    await click(w, "核对限定计划");
    await click(w, confirm);
    expect(sessionStorage.getItem(storageKey)).toBe(row.id);
    expect(w.text()).not.toContain("authorized-reviewer");
    expect(api.mock.calls.map(([path]) => path)).not.toContain(effects);
    phase = "effects-503";
    w.unmount();
    w = attach();
    await flushPromises();
    expect(w.text()).toContain("authorized-reviewer");
    expect(w.text()).not.toContain("receipt-once");
    expect(sessionStorage.getItem(storageKey)).toBe(row.id);
    phase = "ok";
    await vi.advanceTimersByTimeAsync(3000);
    expect(w.text()).toContain("receipt-once");
    phase = "effects-403";
    await vi.advanceTimersByTimeAsync(3000);
    expect(w.text()).toContain("authorized-reviewer");
    expect(w.text()).not.toContain("receipt-once");
    phase = "inactive";
    await vi.advanceTimersByTimeAsync(3000);
    expect(w.text()).not.toContain("account-operator");
    expect(w.text()).not.toContain("authorized-reviewer");
    expect(sessionStorage.getItem(storageKey)).toBeNull();
    expect(api.mock.calls.filter(([path]) => path === operations)).toHaveLength(1);
  } finally { w.unmount(); }
});

it("提交已落单但丢包，切身份不继承，恢复时仍按原键和原体重放", async () => {
  let actor = identity.id;
  const business = new Map<string, string>();
  const sends: RequestInit[] = [];
  const api = vi.fn(async (path: string, init?: RequestInit) => {
    if (path === subjects) return visible(actor);
    if (path.endsWith("/latest")) return snapshot("frozen", actor);
    if (path.endsWith("/preview")) return confirmation();
    if (path === detail) return row;
    if (path === effects) return receipt;
    sends.push(init!);
    const key = new Headers(init!.headers).get("Idempotency-Key")!;
    if (!business.has(key)) business.set(key, `request-${business.size === 0 ? "once" : "duplicate"}`);
    if (sends.length === 1) throw new Error("response lost after commit");
    return { id: business.get(key) };
  });
  const w = mount(AssetInventoryPanel, { props: { api, identity } });
  try {
    await flushPromises();
    await fill(w);
    await click(w, "核对限定计划");
    await click(w, confirm);
    await w.get('[aria-label="接收账号 ID"]').setValue("edited-after-loss");
    expect(button(w, confirm)).toBeUndefined();
    expect(button(w, recover)).toBeDefined();
    expect(sends).toHaveLength(1);
    actor = "other";
    await w.setProps({ identity: { tenant: "other-tenant", id: actor } });
    await flushPromises();
    expect(button(w, recover)).toBeUndefined();
    expect(w.text()).not.toContain("request-once");
    actor = identity.id;
    await w.setProps({ identity });
    await flushPromises();
    await click(w, recover);
    expect(sends).toHaveLength(2);
    expect(sends[0]).toEqual(sends[1]);
    expect(business.size).toBe(1);
    expect(w.text()).toContain("request-once");
    expect(w.text()).toContain("receipt-once");
  } finally { w.unmount(); }
});

it("预览绑定父快照资源版本和动作字段，明确过期后保留输入并重新手动确认", async () => {
  vi.useFakeTimers();
  const fieldPreview = deferred<unknown>(), versionPreview = deferred<unknown>();
  let version = "v1", previews = 0;
  const submissions: any[] = [];
  const api = vi.fn(async (path: string, init?: RequestInit) => {
    if (path === subjects) return visible(identity.id);
    if (path.endsWith("/latest")) return snapshot("same-id", identity.id, version);
    if (path.endsWith("/preview")) {
      previews++;
      if (previews <= 2) return previews === 1 ? fieldPreview.promise : versionPreview.promise;
      return confirmation(`plan-${previews}`);
    }
    if (path === operations) {
      submissions.push({ ...init, payload: JSON.parse(String(init?.body)) });
      if (submissions.length === 1) throw new ApiError("confirmation expired", 409, "confirmed_plan_changed_or_expired");
      return row;
    }
    return path === detail ? row : receipt;
  });
  const w = mount(AssetInventoryPanel, { props: { api, identity } });
  try {
    await flushPromises();
    await fill(w);
    await click(w, "核对限定计划");
    await w.get('[aria-label="接收账号 ID"]').setValue("new-receiver");
    fieldPreview.resolve(confirmation("old-field"));
    await flushPromises();
    expect(button(w, confirm)).toBeUndefined();
    await click(w, "核对限定计划");
    version = "v2";
    await vi.advanceTimersByTimeAsync(3000);
    versionPreview.resolve(confirmation("old-version"));
    await flushPromises();
    expect(button(w, confirm)).toBeUndefined();
    await click(w, "核对限定计划");
    await click(w, confirm);
    expect(button(w, confirm)).toBeUndefined();
    expect(button(w, recover)).toBeUndefined();
    expect(w.text()).toContain("重新核对");
    expect((w.get('[aria-label="接收账号 ID"]').element as HTMLInputElement).value).toBe("new-receiver");
    await click(w, "核对限定计划");
    expect(submissions).toHaveLength(1);
    await click(w, confirm);
    expect(submissions.map((r) => r.payload.confirmed_plan_digest)).toEqual(["plan-3", "plan-4"]);
    expect(submissions[1].payload.actions[0].arguments).toMatchObject({ expected_version: "v2", receiver_account_id: "new-receiver" });
    expect(submissions[0].headers).not.toEqual(submissions[1].headers);
  } finally { w.unmount(); }
});

it("记忆失包不清输入，原轮次恢复后保留下一轮，并向真实父级发出新版选择", async () => {
  const pending = deferred<unknown>();
  const writes: string[] = [];
  const ok = (body: unknown) => ({ ok: true, json: async () => body });
  vi.stubGlobal("fetch", vi.fn(async (path: string, init: RequestInit) => {
    if (!path.endsWith("/turns")) return ok({ id: "sid", version: 4 });
    writes.push(String(init.body));
    return writes.length === 1 ? pending.promise : ok({ id: "sid", version: 5 });
  }));
  const Parent = defineComponent({ setup() {
    const selection = ref<any>(null);
    return () => h("main", [h(MemoryPanel, { token: "secret", role: "employee", onSelection: (value) => { selection.value = value; } }), h("output", JSON.stringify(selection.value))]);
  } });
  const w = mount(Parent);
  try {
    await click(w, "创建会话");
    await w.findAll('input[type="checkbox"]')[2].setValue(true);
    expect(w.get("output").text()).toContain('"session_version":4');
    const [text, facts] = w.findAll("textarea");
    const clear = w.findAll('input:not([type])').at(-1)!;
    await text.setValue("first turn");
    await facts.setValue('{"permission":"read"}');
    await clear.setValue("repo_id");
    await click(w, "确认本轮信息");
    await text.setValue("next turn");
    await facts.setValue('{"permission":"write"}');
    await clear.setValue("department_id");
    pending.reject(new Error("answer lost"));
    await flushPromises();
    expect(w.get('[role="alert"]').text()).toContain("answer lost");
    expect((text.element as HTMLTextAreaElement).value).toBe("next turn");
    await click(w, "确认本轮信息");
    expect(writes).toHaveLength(2);
    expect(writes[0]).toBe(writes[1]);
    expect((text.element as HTMLTextAreaElement).value).toBe("next turn");
    expect((facts.element as HTMLTextAreaElement).value).toBe('{"permission":"write"}');
    expect((clear.element as HTMLInputElement).value).toBe("department_id");
    expect(w.get("output").text()).toContain('"session_version":5');
  } finally { w.unmount(); }
});
