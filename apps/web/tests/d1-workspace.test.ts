import { mount, flushPromises } from "@vue/test-utils";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import App from "../src/App.vue";
import { token, capabilities } from "../src/session";
import {
  legacyPages,
  parseRoute,
  routeHash,
  readView,
  saveView,
} from "../src/workspace-route";
import { capabilityFixture, employeeBusinesses } from "./capability-fixture";
let wrapper: ReturnType<typeof mount>;
beforeEach(() => {
  history.replaceState(null, "", "/approvals");
  localStorage.clear();
  token.value = "";
  capabilities.value = {};
});
afterEach(() => {
  wrapper?.unmount();
  vi.unstubAllGlobals();
});
it.each(legacyPages)("preserves legacy alias %s", (page) => {
  expect(parseRoute("#" + page)).toBe(page);
  expect(parseRoute(routeHash(page))).toBe(page);
});
it("separates object namespaces, rejects malformed ids and stores only user scoped enums", () => {
  expect(parseRoute("#/workspace/requests/one")).toBe("request/one");
  expect(parseRoute("#/workspace/personnel/one")).toBe("personnel/one");
  expect(parseRoute("#/assistant/one")).toBe("assistant/one");
  expect(parseRoute("#/workspace/requests/../../private")).toBe("home");
  saveView("a", "me", "assistant");
  saveView("a", "other", "workspace");
  expect(readView("a", "me")).toBe("assistant");
  expect(readView("b", "me")).toBeUndefined();
});
function setup(actor = "finance") {
  let revoked = false;
  const identity = {
    id: actor,
    tenant: "tenant",
    role: actor === "emp" ? "employee" : "finance",
    can_create: true,
  };
  const caps = capabilityFixture({
    businesses: {
      ...employeeBusinesses,
      onboarding: {
        can_start: false,
        can_read_candidates: false,
        scope: "none",
        reason_code: "onboarding_lead_relationship_required",
      },
    },
    recommended_view: actor === "emp" ? "assistant" : "workspace",
    views: {
      assistant: true,
      workspace: true,
      workspace_scope: "self",
      duty: actor === "emp" ? "employee" : "finance",
    },
  });
  const fetch = vi.fn(async (url: string, init: RequestInit) => {
    if (revoked)
      return {
        ok: false,
        status: 403,
        json: async () => ({ detail: "subject_inactive" }),
      };
    return {
      ok: true,
      json: async () =>
        url.endsWith("/identity")
          ? identity
          : url.endsWith("/capabilities")
            ? caps
            : { items: [] },
    };
  });
  vi.stubGlobal("fetch", fetch);
  wrapper = mount(App);
  return {
    fetch,
    revoke: () => {
      revoked = true;
    },
  };
}
async function login() {
  await wrapper.get("#credential").setValue("synthetic");
  await wrapper.get(".login-card").trigger("submit");
  await flushPromises();
}
it("finance switches using one token without onboarding reads; forged new entry remains denied", async () => {
  const { fetch } = setup();
  await login();
  expect(wrapper.text()).toContain("财务职责");
  await wrapper.get(".interface-switch button:first-child").trigger("click");
  await flushPromises();
  expect(wrapper.find('[aria-label="会话区"]').exists()).toBe(true);
  expect(wrapper.text()).toContain("尚无助手查证活动");
  expect(token.value).toBe("synthetic");
  history.replaceState(null, "", "#new");
  window.dispatchEvent(new HashChangeEvent("hashchange"));
  await flushPromises();
  expect(wrapper.text()).toContain("当前账号暂不能发起入职申请");
  expect(
    fetch.mock.calls.some(([url]) => url.includes("onboarding/personnel")),
  ).toBe(false);
  expect(
    fetch.mock.calls.every(
      ([, init]) => (init.headers as any).Authorization === "Bearer synthetic",
    ),
  ).toBe(true);
});
it("employee default and revocation clear the authenticated interface", async () => {
  const { revoke } = setup("emp");
  await login();
  expect(location.hash).toBe("#/assistant");
  revoke();
  await wrapper.get(".interface-switch button:last-child").trigger("click");
  await flushPromises();
  expect(wrapper.find("#credential").exists()).toBe(true);
  expect(token.value).toBe("");
  expect(capabilities.value).toEqual({});
});
it("late detail cannot refill data after logout and another identity login", async () => {
  const { fetch } = setup();
  const original = fetch.getMockImplementation()!;
  let finish!: (value: any) => void;
  let newIdentity = false;
  fetch.mockImplementation(async (url, init) =>
    url.endsWith("/slow")
      ? await new Promise((resolve) => {
          finish = resolve;
        })
      : newIdentity && url.endsWith("/identity")
        ? {
            ok: true,
            json: async () => ({
              id: "new-user",
              tenant: "other-tenant",
              role: "employee",
              can_create: true,
            }),
          }
        : original(url, init),
  );
  await login();
  history.replaceState(null, "", "#/workspace/requests/slow");
  window.dispatchEvent(new HashChangeEvent("hashchange"));
  await flushPromises();
  await wrapper.get('[aria-label="退出"]').trigger("click");
  newIdentity = true;
  await wrapper.get("#credential").setValue("new-synthetic");
  await wrapper.get(".login-card").trigger("submit");
  await flushPromises();
  finish({
    ok: true,
    json: async () => ({
      id: "slow",
      requester: "old-private-owner",
      snapshot: { facts: { role: "old-private-fact" } },
    }),
  });
  await flushPromises();
  expect(wrapper.text()).not.toContain("old-private");
  expect(location.hash).not.toContain("slow");
  expect(token.value).toBe("new-synthetic");
  expect(wrapper.text()).toContain("new-user");
});
