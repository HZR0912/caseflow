import { flushPromises, mount } from "@vue/test-utils";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import App from "../src/App.vue";
import { capabilityFixture, employeeBusinesses } from "./capability-fixture";

const requests = "/v1/approval-requests";
const conversations = "/v1/assistant/conversations";
const conversationId = "00000000-0000-4000-8000-000000000001";
const proposal = {
  revision: 1,
  proposal_digest: "purchase-preview",
  expires_at: "2099-01-01T00:00:00Z",
  request: {},
  preview: {},
};
const submitted = {
  id: "submitted-procurement",
  requester: "employee",
  status: "awaiting_approval",
  workflow_version: 2,
  current_gate: "finance",
  plan_hash: "submitted-plan-hash",
  decision: null,
  expired: false,
  business_type: "procurement",
};
const response = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });
let app: ReturnType<typeof mount>;

beforeEach(() => {
  history.replaceState(null, "", "/approvals");
  localStorage.clear();
});
afterEach(() => {
  app?.unmount();
  vi.unstubAllGlobals();
});

function serve({ hasSubmission = true } = {}) {
  let approved = false;
  const requestRef = { kind: "approval", id: submitted.id };
  const confirmationId = "purchase-confirmation";
  const conversation = {
    id: conversationId,
    business_type: "procurement",
    version: 1,
    current_revision: proposal.revision,
    proposals: [proposal],
    expires_at: proposal.expires_at,
    turns: [{ role: "user", content: "申请研发席位", version: 1 }],
  };
  const decisions: { actor: string; body: unknown }[] = [];
  const fetch = vi.fn(async (url: string, init: RequestInit) => {
    const actor = new Headers(init.headers).get("Authorization")!.slice(7);
    const canReview = actor !== "employee";
    const canDecide = !approved && actor === "finance";
    const item = {
      ...submitted,
      status: approved ? "approved_ready" : submitted.status,
      can_decide: canDecide,
    };
    if (url === `${requests}/identity`)
      return response({
        id: actor,
        tenant: "test",
        department_id: "eng",
        role: actor === "reviewer" ? "manager" : actor,
        can_review: canReview,
      });
    if (url === "/v1/workspace/capabilities")
      return response(
        capabilityFixture({
          recommended_view: "assistant",
          businesses: employeeBusinesses,
          can_review_requests: canReview,
        }),
      );
    if (url === requests)
      return response({
        items: !hasSubmission
          ? []
          : canReview
            ? [item, { ...item, id: "not-this-gate", can_decide: false }]
            : [item],
      });
    if (url === `${requests}/${submitted.id}`)
      return response({
        ...item,
        snapshot: { procurement: { purpose: "研发席位" } },
      });
    if (
      url === `${requests}/${submitted.id}/decision` &&
      init.method === "POST"
    ) {
      decisions.push({ actor, body: JSON.parse(String(init.body)) });
      if (!canDecide) return response({ detail: "forbidden" }, 403);
      approved = true;
      return response({ ...item, status: "approved_ready", can_decide: false });
    }
    if (actor === "employee") {
      const base = `${conversations}/${conversationId}`;
      if (url === conversations) return response({ items: [conversation] });
      if (url === base)
        return response({
          ...conversation,
          submissions: hasSubmission
            ? [
                {
                  business_key: confirmationId,
                  proposal_digest: proposal.proposal_digest,
                  request_ref: requestRef,
                },
              ]
            : [],
        });
      if (url === `${base}/proposals/1`)
        return response({ ...proposal, available: !hasSubmission });
      if (url === `${base}/confirmations` && init.method === "POST")
        return response({ confirmation_id: confirmationId });
      if (
        url === `${base}/submissions` &&
        init.method === "POST" &&
        JSON.parse(String(init.body)).confirmation_id === confirmationId &&
        new Headers(init.headers).get("Idempotency-Key") === confirmationId
      ) {
        hasSubmission = true;
        return response({ request_ref: requestRef });
      }
      if (url === `${base}/procurement-options`)
        return response({
          catalog: [],
          people: [],
          licenses: [],
          requests: [],
        });
    }
    if (url.startsWith("/v1/assistant/")) return response({ items: [] });
    if (url.endsWith("/background")) return response({ job: null });
    return response({ items: [] });
  });
  vi.stubGlobal("fetch", fetch);
  app = mount(App, { attachTo: document.body });
  return { fetch, decisions };
}

async function login(accessCode: string) {
  await app.get("#credential").setValue(accessCode);
  await app.get(".login-card").trigger("submit");
  await flushPromises();
}

async function click(label: string) {
  const button = app.findAll("button").find((b) => b.text().startsWith(label));
  expect(button, `visible button: ${label}`).toBeDefined();
  expect(button!.attributes("disabled")).toBeUndefined();
  await button!.trigger("click");
  await flushPromises();
}

it("finds the submitted purchase from the assistant and approves the same request only at the eligible account’s gate", async () => {
  const { decisions } = serve({ hasSubmission: false });
  await login("employee");
  expect(location.hash).toBe("#/assistant");
  expect(app.get(".account").text()).toContain("员工");
  expect(
    app.findAll("nav button").some((b) => b.text().includes("我的待办")),
  ).toBe(false);
  await app.get('[aria-label="会话区"] li button').trigger("click");
  await flushPromises();
  await click("确认并提交版本 1");
  await click("我的事项");
  expect(location.hash).toBe("#/workspace/requests");
  expect(app.get("h1").text()).toBe("我的事项");
  await app.get(".request-item").trigger("click");
  await flushPromises();
  expect(location.hash).toBe(`#/workspace/requests/${submitted.id}`);
  expect(app.findAll("button").some((b) => b.text() === "批准计划")).toBe(
    false,
  );
  await click("退出");
  expect(document.activeElement).toBe(app.get("#credential").element);

  await login("reviewer");
  expect(location.hash).toBe("#/assistant");
  await click("我的待办");
  expect(app.findAll(".request-item")).toHaveLength(0);
  await click("退出");

  await login("finance");
  expect(app.get(".account").text()).toContain("财务专员");
  await click("我的待办");
  expect(location.hash).toBe("#/workspace/reviews");
  expect(app.findAll(".request-item")).toHaveLength(1);
  await app.get(".request-item").trigger("click");
  await flushPromises();
  expect(location.hash).toBe(`#/workspace/requests/${submitted.id}`);
  await click("批准计划");
  expect(decisions).toEqual([
    {
      actor: "finance",
      body: expect.objectContaining({
        decision: "approve",
        gate_id: "finance",
        plan_hash: submitted.plan_hash,
        operation_id: expect.any(String),
      }),
    },
  ]);
  await click("返回申请列表");
  expect(location.hash).toBe("#/workspace/reviews");
  expect(app.findAll(".request-item")).toHaveLength(0);
});

it.each([`${requests}/identity`, "/v1/workspace/capabilities"])(
  "does not surface or continue a previous account’s delayed page check at %s",
  async (delayedPath) => {
    const { fetch } = serve();
    await login("finance");
    const live = fetch.getMockImplementation()!;
    let finishOldRequest: ((value: Response) => void) | undefined;
    fetch.mockImplementation(async (url, init) => {
      if (
        url === delayedPath &&
        new Headers(init.headers).get("Authorization") === "Bearer finance"
      )
        return new Promise<Response>((resolve) => {
          finishOldRequest = resolve;
        });
      return live(url, init);
    });

    await click("我的待办");
    expect(finishOldRequest).toBeDefined();
    await click("退出");
    await login("employee");
    const newAccountReads = fetch.mock.calls.length;

    finishOldRequest!(
      response({ detail: "invalid_or_missing_credentials" }, 401),
    );
    await flushPromises();
    expect(app.find('[role="alert"]').exists()).toBe(false);
    expect(location.hash).toBe("#/assistant");
    expect(app.get(".account strong").text()).toBe("employee");
    expect(fetch.mock.calls).toHaveLength(newAccountReads);
    await click("我的事项");
    expect(app.get(".request-item").text()).toContain(submitted.id.slice(0, 8));
  },
);
