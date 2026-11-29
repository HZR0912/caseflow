import { mount, flushPromises } from "@vue/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import App from "../src/App.vue";
import AssistantConversation from "../src/AssistantConversation.vue";
import { ApiError, capabilities, token } from "../src/session";
import { capabilityFixture, employeeBusinesses } from "./capability-fixture";

const root = "/v1/assistant/conversations";
const sid1 = "00000000-0000-4000-8000-000000000101";
const sid2 = "00000000-0000-4000-8000-000000000102";

const wrappers: Array<ReturnType<typeof mount>> = [];

beforeEach(() => {
  history.replaceState(null, "", "/approvals");
  localStorage.clear();
  token.value = "";
  capabilities.value = {};
});

afterEach(() => {
  while (wrappers.length) wrappers.pop()!.unmount();
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

function button(w: ReturnType<typeof mount>, label: string) {
  return w.findAll("button").find((b) => b.text() === label);
}

describe("P0 登录 503 与非 JSON 401 清理", () => {
  it("登录 503 identity_directory_unavailable 显示友好中文提示并立即清除内存 token，且区分 401/403/503", async () => {
    const responses = [
      {
        ok: false,
        status: 503,
        json: async () => ({ detail: "identity_directory_unavailable" }),
      },
      {
        ok: false,
        status: 401,
        json: async () => ({ detail: "invalid_or_missing_credentials" }),
      },
      {
        ok: false,
        status: 403,
        json: async () => ({ detail: "subject_inactive" }),
      },
    ];
    let idx = 0;
    const fetchMock = vi.fn(async () => responses[idx++]);
    vi.stubGlobal("fetch", fetchMock);

    const w = mount(App);
    wrappers.push(w);

    await w.get("#credential").setValue("emp-secret-token");
    await w.get(".login-card").trigger("submit");
    await flushPromises();
    expect(token.value).toBe("");
    expect(w.get('[role="alert"]').text()).toContain("身份目录服务暂不可用");
    expect(w.get('[role="alert"]').text()).not.toContain(
      "identity_directory_unavailable",
    );

    await w.get(".login-card").trigger("submit");
    await flushPromises();
    expect(token.value).toBe("");
    expect(w.get('[role="alert"]').text()).toContain("访问码无效或已失效");

    await w.get(".login-card").trigger("submit");
    await flushPromises();
    expect(token.value).toBe("");
    expect(w.get('[role="alert"]').text()).toContain("当前账号已被停用或撤权");
  });

  it("identity 成功但 capabilities 503 时不留下半登录态，并显示友好中文提示", async () => {
    const identity = {
      id: "emp",
      tenant: "t1",
      role: "employee",
      can_create: true,
    };
    const fetchMock = vi.fn(async (url: string) => {
      if (url.endsWith("/identity"))
        return { ok: true, status: 200, json: async () => identity };
      if (url.endsWith("/capabilities"))
        return {
          ok: false,
          status: 503,
          json: async () => ({ detail: "workspace_capabilities_unavailable" }),
        };
      throw new Error(`Unexpected request: ${url}`);
    });
    vi.stubGlobal("fetch", fetchMock);

    const w = mount(App);
    wrappers.push(w);
    await w.get("#credential").setValue("valid-token");
    await w.get(".login-card").trigger("submit");
    await flushPromises();

    expect(token.value).toBe("");
    expect(capabilities.value).toEqual({});
    expect(w.find(".login-card").exists()).toBe(true);
    expect(w.get('[role="alert"]').text()).toContain(
      "工作台权限服务暂不可用",
    );
    expect(w.get('[role="alert"]').text()).not.toContain(
      "workspace_capabilities_unavailable",
    );
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("非 JSON 响应体的 HTTP 401 仍触发全局会话清理", async () => {
    let fail401Html = false;
    const identity = {
      id: "emp",
      tenant: "t1",
      role: "employee",
      can_create: true,
    };
    const caps = capabilityFixture({
      businesses: employeeBusinesses,
      recommended_view: "workspace",
      views: {
        assistant: true,
        workspace: true,
        workspace_scope: "self",
        duty: "employee",
      },
    });
    const fetchMock = vi.fn(async (url: string) => {
      if (fail401Html) {
        return {
          ok: false,
          status: 401,
          json: async () => {
            throw new SyntaxError("Unexpected token < in JSON");
          },
        };
      }
      return {
        ok: true,
        status: 200,
        json: async () =>
          url.endsWith("/identity")
            ? identity
            : url.endsWith("/capabilities")
              ? caps
              : { items: [] },
      };
    });
    vi.stubGlobal("fetch", fetchMock);

    const w = mount(App);
    wrappers.push(w);

    await w.get("#credential").setValue("valid-token");
    await w.get(".login-card").trigger("submit");
    await flushPromises();
    expect(token.value).toBe("valid-token");
    expect(w.find(".login-card").exists()).toBe(false);

    fail401Html = true;
    await button(w, "刷新")!.trigger("click");
    await flushPromises();

    expect(token.value).toBe("");
    expect(w.find(".login-card").exists()).toBe(true);
    expect(w.get('[role="alert"]').text()).toContain("访问码无效或已失效");
  });
});

describe("P0 采购对话状态恢复、版本单调与单写互斥", () => {
  function procurementFixture(opts: {
    failProposal503?: boolean;
    deferProposal?: boolean;
    withExistingProposal?: boolean;
  } = {}) {
    let version = 1;
    let failProposal = !!opts.failProposal503;
    const existingProposal = opts.withExistingProposal
      ? {
          revision: 1,
          proposal_digest: "old-proposal",
          available: true,
          request: {},
          preview: {
            manifest: null,
            effects: "旧方案",
            full_plan_preview_ready: false,
          },
          expires_at: "2099-01-01T00:00:00Z",
          previous_revision: null,
          changed_fields: [],
        }
      : null;
    const turns: any[] = [
      { turn_key: "t1", version: 1, content: "为我买一席持续集成" },
    ];
    let resolveProposal!: (v: any) => void;
    let proposalStarted!: () => void;
    const proposalStartedPromise = new Promise<void>((r) => {
      proposalStarted = r;
    });

    const api = vi.fn(async (path: string, init?: RequestInit): Promise<any> => {
      if (init?.method === "POST") {
        const body = JSON.parse(String(init.body));
        if (path.endsWith("/turns")) {
          if (body.expected_version !== version) {
            throw new ApiError(
              "会话已有更新，请核对最新版本后重试。",
              409,
              "assistant_version_conflict_reload_required",
              {
                action: "reload_current_version",
                never_replace_idempotency_key: true,
                current_version: version,
                current_revision: null,
              },
              version,
              null,
            );
          }
          version++;
          turns.push({ ...body, version });
          return {
            turn_key: body.turn_key,
            version,
            current_revision: null,
          };
        }
        if (path === "/v1/procurement/quote") {
          return { quote: "signed-quote", total_cents: 5500 };
        }
        if (path.endsWith("/proposals")) {
          proposalStarted();
          if (opts.deferProposal) {
            return await new Promise((r) => {
              resolveProposal = r;
            });
          }
          if (failProposal) {
            failProposal = false;
            throw new ApiError(
              "采购预演服务暂不可用，请稍后重试。",
              503,
              "assistant_procurement_preview_unavailable",
              {
                action: "recover_or_retry_with_original_key",
                never_replace_idempotency_key: true,
                current_version: version,
                current_revision: null,
              },
              version,
              null,
            );
          }
          return { revision: 1, proposal_digest: "d1", available: true };
        }
        if (path.endsWith("/runs")) {
          return {};
        }
      }
      if (path === root)
        return {
          items: [
            {
              id: sid1,
              business_type: "procurement",
              version,
              current_revision: existingProposal?.revision ?? null,
            },
          ],
        };
      if (path.endsWith("/events") || path.endsWith("/unfinished"))
        return { items: [] };
      if (path.endsWith("/procurement-options"))
        return {
          self_id: "emp",
          department_id: "front",
          people: [{ id: "emp", display_name: "员工", department_id: "front" }],
          catalog: [{ item_id: "ci-seat", name: "持续集成", vendor: "Corp" }],
          licenses: [],
          requests: [],
        };
      if (path === `${root}/${sid1}/proposals/1` && existingProposal)
        return existingProposal;
      if (path === `${root}/${sid1}`)
        return {
          id: sid1,
          business_type: "procurement",
          version,
          expires_at: "2099-01-01T00:00:00Z",
          turns: [...turns],
          proposals: existingProposal ? [existingProposal] : [],
          current_revision: existingProposal?.revision ?? null,
          latest_run: null,
          submissions: [],
        };
      throw new Error(`Unexpected path: ${path}`);
    });

    return {
      api,
      proposalStartedPromise,
      finishProposal: () =>
        resolveProposal({ revision: 1, proposal_digest: "d1", available: true }),
      getVersion: () => version,
      setVersion: (v: number) => {
        version = v;
      },
    };
  }

  it("v1→v2 后 POST /proposals 503：不清屏、不丢输入、版本立即同步到 v2，后续发消息不撞 409", async () => {
    const f = procurementFixture({ failProposal503: true });
    const w = mount(AssistantConversation, {
      props: {
        api: f.api,
        conversationId: sid1,
        capabilities: capabilityFixture({ businesses: employeeBusinesses }),
      },
    });
    wrappers.push(w);
    await flushPromises();

    await w.get('[data-testid="assistant-open-draft"]').trigger("click");
    const proc = w.get(".assistant-pane");
    await proc.get('select[aria-label="选择商品"]').setValue("ci-seat");
    await proc.get('select[aria-label="确认使用人"]').setValue(["emp"]);
    await button(proc, "取得报价并预演新方案")!.trigger("click");
    await flushPromises();

    // POST /turns advanced v1->v2, POST /proposals failed 503:
    // 1. Parent version is immediately synced to 2
    expect(w.text()).toContain("会话版本 2");
    // 2. Screen is NOT cleared, user form and chat textarea remain present
    expect(w.find("textarea#assistant-input").exists()).toBe(true);
    expect(w.get('.assistant-conv .turn.step [role="alert"]').text()).toContain("采购预演服务暂不可用");
    expect(w.text()).not.toContain("已提交结果按原确认恢复");

    // 3. Subsequent chat turn uses expected_version: 2 (NO 409!)
    await w.get("textarea#assistant-input").setValue("补充：加急使用");
    await button(w, "保存本轮需求")!.trigger("click");
    await flushPromises();

    const turnCalls = f.api.mock.calls.filter(
      ([p, i]) => i?.method === "POST" && p.endsWith("/turns"),
    );
    expect(turnCalls).toHaveLength(2);
    expect(JSON.parse(String(turnCalls[0][1]!.body)).expected_version).toBe(1);
    expect(JSON.parse(String(turnCalls[1][1]!.body)).expected_version).toBe(2);
    expect(w.text()).toContain("会话版本 3");
  });

  it("旧办理单在采购 turn 推进到 v2 后立即失效，即使后续 proposals 503 也不清屏", async () => {
    const f = procurementFixture({
      failProposal503: true,
      withExistingProposal: true,
    });
    const w = mount(AssistantConversation, {
      props: {
        api: f.api,
        conversationId: sid1,
        capabilities: capabilityFixture({ businesses: employeeBusinesses }),
      },
    });
    wrappers.push(w);
    await flushPromises();

    const state = w.vm as any;
    expect(state.current.current_revision).toBe(1);
    expect(state.proposal.revision).toBe(1);
    expect(state.items[0].version).toBe(1);
    expect(state.items[0].current_revision).toBe(1);

    await w.get("textarea#assistant-input").setValue("保留这条输入");
    await w.get('[data-testid="assistant-open-draft"]').trigger("click");
    const proc = w.get(".assistant-pane");
    await proc.get('select[aria-label="选择商品"]').setValue("ci-seat");
    await proc.get('select[aria-label="确认使用人"]').setValue(["emp"]);
    await button(proc, "取得报价并预演新方案")!.trigger("click");
    await flushPromises();

    expect(state.current.version).toBe(2);
    expect(state.current.current_revision).toBeNull();
    expect(state.proposal).toBeNull();
    expect(state.items[0].version).toBe(2);
    expect(state.items[0].current_revision).toBeNull();
    expect(
      (w.get("textarea#assistant-input").element as HTMLTextAreaElement).value,
    ).toBe("保留这条输入");
    expect(w.get('.assistant-conv .turn.step [role="alert"]').text()).toContain("采购预演服务暂不可用");
    expect(w.find(".assistant-pane").text()).not.toContain("old-proposal");
  });

  it("409 冲突不清屏、不丢用户输入、同步服务端 current_version 且后续重试成功", async () => {
    const f = procurementFixture();
    const w = mount(AssistantConversation, {
      props: {
        api: f.api,
        conversationId: sid1,
        capabilities: capabilityFixture({ businesses: employeeBusinesses }),
      },
    });
    wrappers.push(w);
    await flushPromises();

    // Another tab advanced server version to 4
    f.setVersion(4);
    await w.get("textarea#assistant-input").setValue("我要补充的新说明");
    await button(w, "保存本轮需求")!.trigger("click");
    await flushPromises();

    // 409 returned current_version=4: no screen clear, textarea retains input, version synced to 4
    expect(w.find("textarea#assistant-input").exists()).toBe(true);
    expect(
      (w.get("textarea#assistant-input").element as HTMLTextAreaElement).value,
    ).toBe("我要补充的新说明");
    expect(w.text()).toContain("会话版本 4");
    expect(w.get('[role="alert"]').text()).toContain("会话已有更新");
    expect(w.text()).not.toContain("已提交结果按原确认恢复");

    // Reading the other tab's edits is mandatory before the user can retry.
    expect(button(w, "保存本轮需求")!.attributes("disabled")).toBeDefined();
    f.api.mockRejectedValueOnce(new TypeError("Failed to fetch"));
    await button(w, "重新读取")!.trigger("click");
    await flushPromises();
    expect(button(w, "保存本轮需求")!.attributes("disabled")).toBeDefined();
    expect(w.get('[role="alert"]').text()).toContain("Failed to fetch");
    await button(w, "重新读取")!.trigger("click");
    await flushPromises();
    expect((w.get("textarea#assistant-input").element as HTMLTextAreaElement).value).toBe("我要补充的新说明");
    expect(button(w, "保存本轮需求")!.attributes("disabled")).toBeUndefined();
    await button(w, "保存本轮需求")!.trigger("click");
    await flushPromises();

    const turnCalls = f.api.mock.calls.filter(
      ([p, i]) => i?.method === "POST" && p.endsWith("/turns"),
    );
    expect(turnCalls).toHaveLength(2);
    expect(JSON.parse(String(turnCalls[0][1]!.body)).expected_version).toBe(1);
    expect(JSON.parse(String(turnCalls[1][1]!.body)).expected_version).toBe(4);
    expect(w.text()).toContain("会话版本 5");
  });

  it("会话级单写互斥：子组件写请求未完成前阻止父子并发双写与重复点击", async () => {
    const f = procurementFixture({ deferProposal: true });
    const w = mount(AssistantConversation, {
      props: {
        api: f.api,
        conversationId: sid1,
        capabilities: capabilityFixture({ businesses: employeeBusinesses }),
      },
    });
    wrappers.push(w);
    await flushPromises();

    await w.get('[data-testid="assistant-open-draft"]').trigger("click");
    const proc = w.get(".assistant-pane");
    await proc.get('select[aria-label="选择商品"]').setValue("ci-seat");
    await proc.get('select[aria-label="确认使用人"]').setValue(["emp"]);

    // Click prepare -> starts POST /turns -> /quote -> hangs on POST /proposals
    await button(proc, "取得报价并预演新方案")!.trigger("click");
    await f.proposalStartedPromise;
    await flushPromises();

    // Parent AND child buttons must both be disabled while child write is in flight
    expect(button(w, "保存本轮需求")!.attributes("disabled")).toBeDefined();
    expect(
      button(proc, "取得报价并预演新方案")!.attributes("disabled"),
    ).toBeDefined();

    // Even forced triggers must not fire a second write
    await w.get("textarea#assistant-input").setValue("并发消息");
    await button(w, "保存本轮需求")!.trigger("click");
    await button(proc, "取得报价并预演新方案")!.trigger("click");
    await flushPromises();

    const turnCalls = f.api.mock.calls.filter(
      ([p, i]) => i?.method === "POST" && p.endsWith("/turns"),
    );
    const proposalCalls = f.api.mock.calls.filter(
      ([p, i]) => i?.method === "POST" && p.endsWith("/proposals"),
    );
    expect(turnCalls).toHaveLength(1);
    expect(proposalCalls).toHaveLength(1);

    f.finishProposal();
    await flushPromises();
  });

  it("代际与单调性校验：切换会话丢弃过期回调，且旧版本响应不能回退新版本", async () => {
    let resolveStaleSid1!: (v: any) => void;
    let sid1Reads = 0;
    const api = vi.fn(async (path: string): Promise<any> => {
      if (path === root)
        return {
          items: [
            { id: sid1, business_type: "procurement", version: 3 },
            { id: sid2, business_type: "procurement", version: 1 },
          ],
        };
      if (path.endsWith("/events") || path.endsWith("/unfinished"))
        return { items: [] };
      if (path.endsWith("/procurement-options"))
        return {
          self_id: "emp",
          department_id: "front",
          people: [{ id: "emp", display_name: "员工", department_id: "front" }],
          catalog: [{ item_id: "ci-seat", name: "持续集成", vendor: "Corp" }],
          licenses: [],
          requests: [],
        };
      if (path === `${root}/${sid1}`) {
        sid1Reads++;
        if (sid1Reads === 1) {
          return await new Promise((r) => {
            resolveStaleSid1 = r;
          });
        }
        return {
          id: sid1,
          business_type: "procurement",
          version: 3,
          expires_at: "2099-01-01T00:00:00Z",
          turns: [{ turn_key: "t1", version: 3, content: "会话1内容" }],
          proposals: [],
          current_revision: null,
          latest_run: null,
          submissions: [],
        };
      }
      if (path === `${root}/${sid2}`)
        return {
          id: sid2,
          business_type: "procurement",
          version: 1,
          expires_at: "2099-01-01T00:00:00Z",
          turns: [{ turn_key: "t2", version: 1, content: "会话2内容" }],
          proposals: [],
          current_revision: null,
          latest_run: null,
          submissions: [],
        };
      throw new Error(`Unexpected path: ${path}`);
    });

    const w = mount(AssistantConversation, {
      props: {
        api,
        conversationId: sid1,
        capabilities: capabilityFixture({ businesses: employeeBusinesses }),
      },
    });
    wrappers.push(w);
    await flushPromises();

    // Switch to sid2 before sid1's first load resolves
    await w.setProps({ conversationId: sid2 });
    await flushPromises();
    expect(w.text()).toContain("会话2内容");

    // Now stale sid1 response arrives -> must be discarded!
    resolveStaleSid1({
      id: sid1,
      business_type: "procurement",
      version: 9,
      expires_at: "2099-01-01T00:00:00Z",
      turns: [{ turn_key: "t1", version: 9, content: "过期会话1" }],
      proposals: [],
      current_revision: null,
      latest_run: null,
      submissions: [],
    });
    await flushPromises();
    expect(w.text()).toContain("会话2内容");
    expect(w.text()).not.toContain("过期会话1");
  });

  it("版本号严格单调：旧版本 409 或过期读回绝不覆盖新版本", async () => {
    const f = procurementFixture();
    f.setVersion(3);
    const w = mount(AssistantConversation, {
      props: {
        api: f.api,
        conversationId: sid1,
        capabilities: capabilityFixture({ businesses: employeeBusinesses }),
      },
    });
    wrappers.push(w);
    await flushPromises();
    expect(w.text()).toContain("会话版本 3");

    // Simulate a stale server/proxy response reporting an older version (1 < 3)
    f.setVersion(1);
    await w.get("textarea#assistant-input").setValue("保留这条输入");
    await button(w, "保存本轮需求")!.trigger("click");
    await flushPromises();

    // Must NOT downgrade from 3 to 1, and must keep textarea content
    expect(w.text()).toContain("会话版本 3");
    expect(w.text()).not.toContain("会话版本 1");
    expect(
      (w.get("textarea#assistant-input").element as HTMLTextAreaElement).value,
    ).toBe("保留这条输入");
  });
});
