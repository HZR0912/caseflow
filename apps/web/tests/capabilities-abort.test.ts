import { flushPromises, mount } from "@vue/test-utils";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import App from "../src/App.vue";
import { capabilityFixture } from "./capability-fixture";

const requests = "/v1/approval-requests";
const capabilityPath = "/v1/workspace/capabilities";
const response = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });
const actorCapabilities = (actor: string) =>
  response(capabilityFixture({ can_review_requests: actor !== "employee" }));
let app: ReturnType<typeof mount> | undefined;

beforeEach(() => {
  history.replaceState(null, "", "/approvals");
  localStorage.clear();
});

afterEach(() => {
  app?.unmount();
  app = undefined;
  vi.unstubAllGlobals();
});

function deferredResponse() {
  let resolve!: (value: Response) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<Response>((done, fail) => {
    resolve = done;
    reject = fail;
  });
  return { promise, resolve, reject };
}

function serve() {
  const handlers = {
    capabilities: (actor: string, _signal: AbortSignal) =>
      actorCapabilities(actor) as Response | Promise<Response>,
    list: (_actor: string) =>
      response({ items: [] }) as Response | Promise<Response>,
  };
  const reads: { actor: string; signal: AbortSignal }[] = [];
  const fetch = vi.fn(async (url: string, init: RequestInit) => {
    const actor = new Headers(init.headers).get("Authorization")!.slice(7);
    if (url === `${requests}/identity`)
      return response({
        id: actor,
        tenant: "test",
        department_id: "eng",
        role: actor === "reviewer" ? "manager" : actor,
        can_review: actor !== "employee",
      });
    if (url === capabilityPath) {
      expect(init.signal).toBeInstanceOf(AbortSignal);
      const signal = init.signal!;
      reads.push({ actor, signal });
      return handlers.capabilities(actor, signal);
    }
    if (url === requests) return handlers.list(actor);
    return response({ items: [] });
  });
  vi.stubGlobal("fetch", fetch);
  app = mount(App, { attachTo: document.body });
  return { handlers, reads, fetch };
}

function expectState(state: "idle" | "loading" | "ready" | "error") {
  const root = app!.get("[data-capabilities-state]");
  expect(root.attributes("data-capabilities-state")).toBe(state);
  expect(root.attributes("data-capabilities-ready")).toBe(
    state === "ready" ? "true" : "false",
  );
}

async function login(actor: string) {
  await app!.get("#credential").setValue(actor);
  await app!.get(".login-card").trigger("submit");
  await flushPromises();
}

async function logout() {
  await app!.get(".account-exit").trigger("click");
  await flushPromises();
}

async function navigate(hash: string) {
  history.replaceState(null, "", hash);
  window.dispatchEvent(new HashChangeEvent("hashchange"));
  await flushPromises();
}

function showsReviewNav() {
  return app!.findAll("nav button").some((b) => b.text().includes("我的待办"));
}

it("aborts old roles' requests and keeps the latest role ready, even after a late response", async () => {
  const { handlers, reads, fetch } = serve();
  await login("finance");
  expectState("ready");
  const oldFinance = deferredResponse();
  handlers.capabilities = (_actor, signal) => {
    signal.addEventListener(
      "abort",
      // Some fetch adapters use a generic error on abort.
      () => oldFinance.reject(new Error("request canceled")),
      { once: true },
    );
    return oldFinance.promise;
  };
  await navigate("#/workspace/requests");
  expectState("loading");
  const finance = reads.at(-1)!;
  expect(finance.actor).toBe("finance");
  await logout();
  expect(finance.signal.aborted).toBe(true);
  expectState("idle");
  expect(app!.find('[role="alert"]').exists()).toBe(false);

  handlers.capabilities = actorCapabilities;
  await login("reviewer");
  expectState("ready");
  expect(showsReviewNav()).toBe(true);
  const oldReviewer = deferredResponse();
  handlers.capabilities = () => oldReviewer.promise;
  await navigate("#/workspace/requests");
  expectState("loading");
  const reviewer = reads.at(-1)!;
  expect(reviewer.actor).toBe("reviewer");
  await logout();
  expect(reviewer.signal.aborted).toBe(true);

  const current = deferredResponse();
  handlers.capabilities = () => current.promise;
  await login("employee");
  expectState("loading");
  const employee = reads.at(-1)!;
  expect(employee.actor).toBe("employee");
  expect(employee.signal).not.toBe(reviewer.signal);
  current.resolve(actorCapabilities("employee"));
  await flushPromises();
  expectState("ready");
  const readsAfterLogin = fetch.mock.calls.length;
  oldReviewer.resolve(response({ detail: "invalid_or_missing_credentials" }, 401));
  await flushPromises();
  expectState("ready");
  expect(employee.signal.aborted).toBe(false);
  expect(app!.get(".account strong").text()).toBe("employee");
  expect(showsReviewNav()).toBe(false);
  expect(app!.find('[role="alert"]').exists()).toBe(false);
  expect(fetch.mock.calls).toHaveLength(readsAfterLogin);
});

it("aborts a superseded page check without resetting the newer request's loading state", async () => {
  const { handlers, reads } = serve();
  await login("employee");
  const first = deferredResponse();
  handlers.capabilities = (_actor, signal) => {
    signal.addEventListener("abort", () => first.reject(signal.reason), { once: true });
    return first.promise;
  };
  await navigate("#/workspace/requests");
  const prior = reads.at(-1)!;
  expectState("loading");

  const next = deferredResponse();
  handlers.capabilities = () => next.promise;
  await navigate("#/workspace/settings");
  expect(prior.signal.aborted).toBe(true);
  expect(reads.at(-1)!.signal).not.toBe(prior.signal);
  expectState("loading");
  expect(app!.find('[role="alert"]').exists()).toBe(false);

  next.resolve(actorCapabilities("employee"));
  await flushPromises();
  expectState("ready");
});

it("aborts capabilities during unmount without continuing the login", async () => {
  const { handlers, reads, fetch } = serve();
  const pending = deferredResponse();
  handlers.capabilities = (_actor, signal) => {
    signal.addEventListener("abort", () => pending.reject(signal.reason), { once: true });
    return pending.promise;
  };
  await login("employee");
  expectState("loading");
  const loginPage = app!.get(".login-page").element;
  const callsBeforeUnmount = fetch.mock.calls.length;
  app!.unmount();
  app = undefined;
  await flushPromises();

  expect(reads.at(-1)!.signal.aborted).toBe(true);
  expect(loginPage.querySelector('[role="alert"]')).toBeNull();
  expect(fetch.mock.calls).toHaveLength(callsBeforeUnmount);
});

it("publishes ready only after the login commits the capabilities and the initial list", async () => {
  const { handlers, reads } = serve();
  const pendingCapabilities = deferredResponse();
  const pendingList = deferredResponse();
  handlers.capabilities = () => pendingCapabilities.promise;
  handlers.list = () => pendingList.promise;
  expectState("idle");
  await login("employee");
  expectState("loading");
  expect(reads.at(-1)!.signal.aborted).toBe(false);

  pendingCapabilities.resolve(actorCapabilities("employee"));
  await flushPromises();
  expectState("loading");
  expect(app!.find(".app-shell").exists()).toBe(false);

  pendingList.resolve(response({ items: [] }));
  await flushPromises();
  expectState("ready");
  expect(app!.get(".app-shell").attributes("data-capabilities-ready")).toBe("true");
});

it("distinguishes a named AbortError from a real capability failure", async () => {
  const { handlers, reads } = serve();
  handlers.capabilities = async () => {
    throw new DOMException("Canceled", "AbortError");
  };
  await login("employee");
  expect(reads.at(-1)!.signal.aborted).toBe(false);
  expectState("idle");
  expect(app!.find('[role="alert"]').exists()).toBe(false);

  handlers.capabilities = () => response({ detail: "workspace_capabilities_unavailable" }, 503);
  await login("employee");
  expectState("error");
  expect(app!.find('[role="alert"]').exists()).toBe(true);
});

it("shows error and an alert for a capabilities fetch TypeError without an abort", async () => {
  const { handlers, reads } = serve();
  const failure = deferredResponse();
  handlers.capabilities = () => failure.promise;
  await login("employee");
  expectState("loading");
  const check = reads.at(-1)!;
  expect(check.actor).toBe("employee");
  expect(check.signal.aborted).toBe(false);

  failure.reject(new TypeError("Failed to fetch capabilities"));
  await flushPromises();
  expect(check.signal.aborted).toBe(false);
  expectState("error");
  expect(app!.get('[role="alert"]').text()).toContain("网络连接失败");
  expect(app!.get('[role="alert"]').text()).not.toContain("Failed to fetch capabilities");
});

it("ignores a late fetch TypeError from an aborted role after the next role is ready", async () => {
  const { handlers, reads } = serve();
  await login("reviewer");
  const stale = deferredResponse();
  handlers.capabilities = () => stale.promise;
  await navigate("#/workspace/requests");
  expectState("loading");
  const oldCheck = reads.at(-1)!;
  expect(oldCheck.actor).toBe("reviewer");
  await logout();
  expect(oldCheck.signal.aborted).toBe(true);

  handlers.capabilities = actorCapabilities;
  await login("employee");
  const current = reads.at(-1)!;
  expect(current.actor).toBe("employee");
  expectState("ready");
  stale.reject(new TypeError("Failed to fetch capabilities"));
  await flushPromises();
  expectState("ready");
  expect(current.signal.aborted).toBe(false);
  expect(app!.get(".account strong").text()).toBe("employee");
  expect(showsReviewNav()).toBe(false);
  expect(app!.find('[role="alert"]').exists()).toBe(false);
});
