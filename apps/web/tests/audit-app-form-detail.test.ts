import { flushPromises, mount } from "@vue/test-utils";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import App from "../src/App.vue";
import ReconciliationPanel from "../src/ReconciliationPanel.vue";
import { capabilities, token } from "../src/session";
import { capabilityFixture, employeeBusinesses } from "./capability-fixture";

const requests = "/v1/approval-requests";
const previewPath = "/v1/plans/preview";
const capsPath = "/v1/workspace/capabilities";
const timeline = '[aria-label="业务时间线"]';
const reconciliation = '[aria-label="异常对账与结案"]';
const form = ".request-form form";
const date = "2026-11-02T00:00:00Z";
const response = (value: unknown, status = 200) => new Response(JSON.stringify(value), { status });
const denied = (code: string, status = 409) => response({ detail: code }, status);
const granted = capabilityFixture({ businesses: employeeBusinesses });
const candidate = {
  person_id: "emp", status: "confirmed", display_name: "测试员工", username: "emp",
  department_id: "eng", job_role: "engineer", version: 1, template_version: 1,
  repo_id: "repo", project_id: "project", email_domain: "example.test",
};
const approval = (id: string, extra = {}) => ({
  id, requester: "owner", status: "awaiting_approval", plan_hash: "hash",
  snapshot: {}, created_at: date, expires_at: date,
  workflow_version: 2, current_gate: "foundation", gates: [], can_decide: true, ...extra,
});
const eventPage = (actor: string) => ({
  items: [{ id: 1, actor, status: "awaiting_approval", created_at: date }],
  has_more: false, next_cursor: 1,
});
function deferred() {
  let resolve!: (value: Response) => void;
  const promise = new Promise<Response>((done) => { resolve = done; });
  return { promise, resolve };
}
let app: ReturnType<typeof mount>;
beforeEach(() => {
  token.value = "";
  capabilities.value = {};
  localStorage.clear();
  history.replaceState(null, "", "/approvals");
});
afterEach(() => {
  app?.unmount();
  vi.unstubAllGlobals();
});
function serve(hash: string, overrides?: (url: string, method: string) => Response | Promise<Response> | undefined) {
  history.replaceState(null, "", hash);
  let previews = 0;
  const fetch = vi.fn(async (url: string, init: RequestInit = {}) => {
    const method = init.method ?? "GET";
    const custom = overrides?.(url, method);
    if (custom) return custom;
    if (url === `${requests}/identity`) return response({
      id: new Headers(init.headers).get("Authorization")!.slice(7), tenant: "tenant", role: "manager",
      can_create: true, can_review: true, can_reconcile: true, can_resolve: true,
    });
    if (url === capsPath) return response(granted);
    if (url === requests) return method === "POST" ? response(approval("created")) : response({ items: [] });
    if (url === "/v1/onboarding/personnel") return response({ items: [candidate] });
    if (url === "/v1/procurement/catalog") return response({ items: [{ item_id: "seat", name: "编译工具", vendor: "供应商" }] });
    if (url === "/v1/procurement/quote") return response({ item_id: "seat", name: "编译工具", total_cents: 200, quote: "signed-quote", valid_until: date });
    if (url === previewPath) {
      const n = ++previews;
      return response({ status: "awaiting_approval", confirmation_digest: `digest-${n}`, auto_confirmation: `signature-${n}`,
        evidence: [{ chunk_id: "policy@1#chunk", citation: "入职制度", quote: "主管审批" }],
      });
    }
    if (url === "/v1/policies/chunk") return response({
      chunk_id: "policy@1#chunk", title: "入职制度", version: "1", body: "主管审批", char_start: 0, char_end: 4,
      source: "policy.md", effective_date: "2026-01-01",
    });
    if (url.includes("/events?")) return response(eventPage(url.split("/")[3] + "-event"));
    if (url.startsWith(requests + "/")) return response(approval(url.split("/")[3]));
    return response({});
  });
  vi.stubGlobal("fetch", fetch);
  app = mount(App, { attachTo: document.body });
  return {
    calls: (path: string, method = "GET") => fetch.mock.calls.filter(([url, init]) => url.split("?")[0] === path && (init?.method ?? "GET") === method),
    posts: () => fetch.mock.calls.filter(([url, init]) => url === requests && init?.method === "POST").map(([, init]) => ({
      body: init!.body, key: new Headers(init!.headers).get("Idempotency-Key"),
    })),
  };
}
function button(text: string) {
  const result = app.findAll("button").find((node) => node.text().trim() === text);
  if (!result) throw new Error(`Missing button ${text}: ${app.text()}`);
  return result;
}
async function click(text: string) {
  (button(text).element as HTMLButtonElement).click();
  await flushPromises();
}
async function login(actor = "lead") {
  await app.get("#credential").setValue(actor);
  await app.get(".login-card").trigger("submit");
  await flushPromises();
}
async function navigate(hash: string) {
  history.replaceState(null, "", hash);
  window.dispatchEvent(new HashChangeEvent("hashchange"));
  await flushPromises();
}
async function editOnboarding() {
  await click("使用表单填写");
  await app.get(`${form} .personnel-option input`).setValue(true);
  await click("核对人员");
  await app.get("#request-description").setValue("保留的入职说明");
}
async function preview() {
  await click("继续预览计划");
  await app.get(`${form} button[type=submit]`).trigger("submit");
  await flushPromises();
}
async function confirm() {
  await app.get(`${form} .checkbox-label input`).setValue(true);
  await click("确认计划并提交审批");
}

it("原生点击计划原文只读取制度片段，明确确认才创建申请", async () => {
  const server = serve("#new");
  await login();
  await editOnboarding();
  await preview();
  await app.get(`${form} .checkbox-label input`).setValue(true);
  await app.get(".plan-preview details summary").trigger("click");
  await click("查看原文段落");
  expect(server.calls("/v1/policies/chunk", "POST")).toHaveLength(1);
  expect(app.get(".evidence-body mark").text()).toBe("主管审批");
  expect(server.posts()).toHaveLength(0);
  await click("确认计划并提交审批");
  expect(server.posts()).toHaveLength(1);
});

it.each(["preview", "create"])("直购例外在 %s 被拒后返回采购步骤，保留人员、用途和报价", async (stage) => {
  let first = true;
  const code = "procurement_lead_exception_explanation_required";
  const server = serve("#new", (url, method) => {
    if (first && (stage === "preview" ? url === previewPath : url === requests && method === "POST")) {
      first = false;
      return denied(code);
    }
  });
  await login();
  await editOnboarding();
  await app.get(`${form} input[type=checkbox]`).setValue(true);
  await flushPromises();
  await app.get(".onboarding-purchase label:nth-of-type(2) input").setValue("开发工具");
  await app.get(".onboarding-purchase select").setValue(["seat"]);
  await click("获取入职采购报价");
  await preview();
  if (stage === "create") await confirm();
  expect(app.text()).toContain("采购例外说明（必填）");
  expect(app.text()).toContain("编译工具");
  expect(server.posts()).toHaveLength(stage === "create" ? 1 : 0);
  await app.get(".onboarding-purchase textarea").setValue("  说明为何必须购买  ");
  await preview();
  const [, latest] = server.calls(previewPath, "POST");
  const input = JSON.parse(String(latest[1]!.body));
  expect(input.target_person_ids).toEqual(["emp"]);
  expect(input.procurement).toEqual({
    purpose: "开发工具", exception_reason: "说明为何必须购买", expected_total_cents: 200,
    lines: [{ item_id: "seat", quantity: 1, quote: "signed-quote" }],
  });
  expect((app.get(`${form} .checkbox-label input`).element as HTMLInputElement).checked).toBe(false);
  await confirm();
  expect(JSON.parse(String(server.posts().at(-1)!.body)).procurement).toEqual(input.procurement);
});

it("引用已批准需求不夹带直购说明或用途", async () => {
  const server = serve("#new");
  await login();
  await editOnboarding();
  await app.get(`${form} input[type=checkbox]`).setValue(true);
  await flushPromises();
  await app.get(".onboarding-purchase textarea").setValue("仅直购使用");
  await app.get(".onboarding-purchase input").setValue(" prior-demand ");
  await preview();
  expect(JSON.parse(String(server.calls(previewPath, "POST")[0][1]!.body)).procurement).toEqual({ demand_request_id: "prior-demand" });
});

it.each(["confirmed_plan_changed_or_expired", "confirmed_plan_changed"])("正式创建明确拒绝 %s 后必须重新预览和核对", async (code) => {
  let first = true;
  const server = serve("#new", (url, method) => {
    if (url === requests && method === "POST" && first) { first = false; return denied(code); }
  });
  await login();
  await editOnboarding();
  await preview();
  const originalForm = app.get(form).element;
  await confirm();
  expect(app.get(form).element).toBe(originalForm);
  expect(app.text()).toContain("原计划已变更或过期");
  expect(app.find(`${form} .checkbox-label input`).exists()).toBe(false);
  await app.get(form).trigger("submit");
  await flushPromises();
  expect((app.get(`${form} .checkbox-label input`).element as HTMLInputElement).checked).toBe(false);
  await app.get(form).trigger("submit");
  await flushPromises();
  expect(server.posts()).toHaveLength(1);
  await confirm();
  const [firstPost, secondPost] = server.posts();
  expect(secondPost.key).not.toBe(firstPost.key);
  expect(JSON.parse(String(secondPost.body))).toMatchObject({
    confirmed_plan_digest: "digest-2", auto_confirmation: "signature-2", target_person_ids: ["emp"],
    text: expect.stringContaining("保留的入职说明"),
  });
});

it("创建结果丢失后只允许主动重试原键原体，后续 409 不会覆盖未知结果", async () => {
  let attempts = 0;
  const server = serve("#new", (url, method) => {
    if (url === requests && method === "POST") {
      attempts++;
      if (attempts === 1) return Promise.reject(new TypeError("Failed to fetch"));
      if (attempts === 2) return denied("confirmed_plan_changed_or_expired");
    }
  });
  await login();
  await editOnboarding();
  await preview();
  await confirm();
  expect(server.posts()).toHaveLength(1);
  expect(app.text()).toContain("上次提交结果尚未确认");
  await app.get(form).trigger("submit");
  expect(server.posts()).toHaveLength(1);
  await click("按原确认重试提交");
  expect(app.text()).toContain("上次提交结果尚未确认");
  await click("按原确认重试提交");
  const [original, retry, nextRetry] = server.posts();
  expect(original.key).toBeTruthy();
  expect(retry).toEqual(original);
  expect(nextRetry).toEqual(original);
  expect(server.calls(previewPath, "POST")).toHaveLength(1);
});

it.each(["allowed", "denied"])("权限重验失败后仍读取普通列表，显式重读按后端权限 %s 恢复", async (retryMode) => {
  let mode = "allowed";
  const server = serve("#requests", (url) => {
    if (url === capsPath && mode === "unavailable") return denied("workspace_capabilities_unavailable", 503);
    if (url === capsPath && mode === "denied") return response(capabilityFixture());
  });
  await login();
  mode = "unavailable";
  await navigate("#new");
  expect(app.get("[data-capabilities-state]").attributes("data-capabilities-state")).toBe("error");
  expect(app.get('[role="alert"]').text()).toContain("无法核对当前账号的工作台权限");
  expect(app.find(".conversation-workspace").exists()).toBe(false);
  expect(app.find(".request-form").exists()).toBe(false);
  expect(server.calls("/v1/onboarding/personnel")).toHaveLength(0);
  expect(server.calls(requests)).toHaveLength(2);
  mode = retryMode;
  await click("重新读取权限");
  expect(app.find('[role="alert"]').exists()).toBe(false);
  if (retryMode === "allowed") {
    await click("使用表单填写");
    expect(app.find(".request-form").exists()).toBe(true);
  } else {
    expect(app.find(".conversation-workspace").exists()).toBe(false);
    expect(app.find(".request-form").exists()).toBe(false);
  }
});

it("父审批正在写入时，原生点击和直接 submit 均无法退回", async () => {
  const decision = deferred();
  const server = serve("#/workspace/requests/a", (url, method) => {
    if (url === `${requests}/a/decision` && method === "POST") return decision.promise;
  });
  await login();
  const panel = app.get('[aria-label="退回补正"]');
  await panel.get("summary").trigger("click");
  await panel.get("textarea").setValue("补充用途");
  await panel.get("input").setValue("purpose");
  await click("批准计划");
  expect(server.calls(`${requests}/a/decision`, "POST")).toHaveLength(1);
  expect(panel.get("textarea").attributes("disabled")).toBeDefined();
  (panel.get("button").element as HTMLButtonElement).click();
  await panel.get("form").trigger("submit");
  expect(server.calls(`${requests}/a/return-for-correction`, "POST")).toHaveLength(0);
  decision.resolve(denied("approval_busy_retry"));
  await flushPromises();
  await click("记录退回并停止旧授权");
  expect(server.calls(`${requests}/a/return-for-correction`, "POST")).toHaveLength(1);
});

const pendingReconciliation = {
  status: "open", events: [], resolution: null,
  latest_evidence: {
    id: "first", journal_hash: "journal", observed_at: date, expires_at: date,
    items: [{ step_id: "old-evidence", state: "retained" }],
    can_confirm_compensated: false, can_accept_observed_state: true,
  },
};
const closedReconciliation = {
  status: "closed", events: [], latest_evidence: null,
  resolution: { decision: "accept_observed_state", reason: "另一处理人已结案", actor: "other", resolved_at: date },
};
function reconciliationServer(outcome: string) {
  const read = deferred();
  let count = 0;
  const server = serve("#/workspace/requests/a", (url) => {
    if (url === `${requests}/a`) return response(approval("a", { execution: { status: "failed", steps: [] } }));
    if (url === `${requests}/a/reconciliation`) return ++count === 1 ? response(pendingReconciliation) : read.promise;
    if (url === `${requests}/a/resolve`) return denied(outcome);
    if (url === `${requests}/a/reconcile`) return response(pendingReconciliation);
  });
  return { ...server, read };
}
async function resolveReconciliation() {
  await app.get(`${reconciliation} select`).setValue("accept_observed_state");
  await app.get(`${reconciliation} textarea`).setValue("保留本次核对说明");
  await click("接受当前影响并结案");
}

it.each(["closed", "read failed", "unmounted"])("已被结案时撤销旧对账视图，按重读结果处理：%s", async (outcome) => {
  const server = reconciliationServer("reconciliation_already_closed");
  await login();
  const panel = app.getComponent(ReconciliationPanel);
  expect(panel.text()).toContain("old-evidence");
  await resolveReconciliation();
  expect(panel.text()).not.toContain("old-evidence");
  expect(panel.find("button").exists()).toBe(false);
  expect(panel.emitted("state")).toEqual([["open"]]);
  expect(server.calls(`${requests}/a/reconciliation`)).toHaveLength(2);
  if (outcome === "unmounted") await navigate("#/workspace/requests/b");
  server.read.resolve(outcome === "read failed" ? denied("backend_unavailable", 503) : response(closedReconciliation));
  await flushPromises();
  expect(server.calls(`${requests}/a/resolve`, "POST")).toHaveLength(1);
  expect(panel.emitted("closed")).toBeUndefined();
  if (outcome === "closed") {
    expect(panel.emitted("state")).toEqual([["open"], ["closed"]]);
    expect(app.text()).toContain("另一处理人已结案");
    expect(app.text()).toContain("已人工结案，处理记录保留在下方");
  } else {
    expect(panel.emitted("state")).toEqual([["open"]]);
    expect(app.text()).not.toContain("另一处理人已结案");
    expect(app.find(`${reconciliation} select`).exists()).toBe(false);
    if (outcome === "read failed") expect(panel.text()).toContain("无法重新读取对账记录");
  }
});

it("过期对账证据不能再提交，重新核对后重置决定但保留说明", async () => {
  const server = reconciliationServer("reconciliation_evidence_expired");
  await login();
  await resolveReconciliation();
  expect(app.find(`${reconciliation} select`).exists()).toBe(false);
  expect(app.text()).not.toContain("old-evidence");
  await click("核对供应方实际结果");
  expect((app.get(`${reconciliation} select`).element as HTMLSelectElement).value).toBe("keep_open");
  expect((app.get(`${reconciliation} textarea`).element as HTMLTextAreaElement).value).toBe("保留本次核对说明");
  expect(server.calls(`${requests}/a/resolve`, "POST")).toHaveLength(1);
});

it("A 时间线拒绝不会隐藏 B，持续拒绝每次仅请求一次，用户可重试恢复同单", async () => {
  let authorized = false;
  const aEvents = `${requests}/a/events`;
  const server = serve("#/workspace/requests/a", (url) => {
    if (url.startsWith(aEvents) && !authorized) return denied("event_access_denied", 403);
  });
  await login();
  expect(app.find(timeline).exists()).toBe(false);
  expect(server.calls(aEvents)).toHaveLength(1);
  expect(server.calls(`${requests}/a`)).toHaveLength(2);
  await click("重新读取业务时间线");
  expect(app.find(timeline).exists()).toBe(false);
  expect(server.calls(aEvents)).toHaveLength(2);
  await navigate("#/workspace/requests/b");
  expect(app.get(timeline).text()).toContain("b-event");
  await navigate("#/workspace/requests/a");
  expect(server.calls(aEvents)).toHaveLength(3);
  authorized = true;
  await click("重新读取业务时间线");
  expect(server.calls(aEvents)).toHaveLength(4);
  expect(app.get(timeline).text()).toContain("a-event");
  expect(app.text()).not.toContain("b-event");
});

it("事件和详情均拒绝时撤下旧详情且不重挂时间线", async () => {
  let detailReads = 0;
  const server = serve("#/workspace/requests/a", (url) => {
    if (url === `${requests}/a` && ++detailReads === 2) return denied("out_of_department_scope", 403);
    if (url.startsWith(`${requests}/a/events?`)) return denied("event_access_denied", 403);
  });
  await login();
  expect(app.find(".detail-page").exists()).toBe(false);
  expect(app.find(timeline).exists()).toBe(false);
  expect(server.calls(`${requests}/a/events`)).toHaveLength(1);
  expect(server.calls(`${requests}/a`)).toHaveLength(2);
});

it("迟到的 A 事件拒绝不能清掉 B 详情或时间线", async () => {
  const late = deferred();
  const server = serve("#/workspace/requests/a", (url) => {
    if (url.startsWith(`${requests}/a/events`)) return late.promise;
  });
  await login();
  expect(server.calls(`${requests}/a/events`)).toHaveLength(1);
  await navigate("#/workspace/requests/b");
  expect(app.get(timeline).text()).toContain("b-event");
  late.resolve(denied("out_of_department_scope", 403));
  await flushPromises();
  expect(app.get(timeline).text()).toContain("b-event");
  expect(app.text()).not.toContain("当前无法读取业务时间线");
  expect(server.calls(`${requests}/a`)).toHaveLength(1);
});
