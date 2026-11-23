import { flushPromises, mount } from "@vue/test-utils";
import { expect, it, vi } from "vitest";
import ProcurementPanel from "../src/ProcurementPanel.vue";
import { ApiError } from "../src/session";

const sid = "bfe4eead-0a02-4c88-b49d-4296cc37ebab";
const path = `/v1/assistant/conversations/${sid}/procurement-workspace`;
const draft = {
  lines: [{ item_id: "ci-seat", quantity: 3, assignee_ids: ["emp"] }],
  purpose: "研发席位",
  budget_cents: 16500,
  assignment_intent: "buy_then_assign" as const,
};
const saved = { version: 4, draft, request_ref: null };
const price = {
  quote: "signed-quote", quote_id: "q1", quantity: 3, item_id: "ci-seat",
  total_cents: 16500, valid_until: "2027-11-03T00:00:00Z",
};

function mountWorkspace(routes: Record<string, unknown> = {}) {
  const api = vi.fn(async (url: string, init?: RequestInit) => {
    const key = `${init?.method || "GET"} ${url}`;
    const reply = ({
      [`GET ${path}`]: saved,
      "GET /v1/procurement/capabilities": { can_create: true },
      "GET /v1/procurement/catalog": {
        items: [{ item_id: "ci-seat", name: "CI", unit_price_cents: 5500 }],
      },
      "GET /v1/procurement/people": {
        items: [{ id: "emp", department_id: "front" }],
        department_id: "front",
      },
      "GET /v1/procurement/threshold": { threshold_cents: 500000 },
      "GET /v1/procurement/available-licenses": { items: [] },
      "GET /v1/procurement/requests": { items: [] },
      ...routes,
    } as Record<string, unknown>)[key];
    if (reply === undefined) throw new Error(`unexpected ${key}`);
    return typeof reply === "function" ? reply() : reply;
  });
  const view = mount(ProcurementPanel, {
    props: { api, identity: { tenant: "test", id: "emp" }, conversationId: sid },
  });
  return { api, view };
}

it("loads the saved demand by conversation ID and discards unsaved edits without a write", async () => {
  const { api, view } = mountWorkspace();
  try {
    await flushPromises();
    expect(api).toHaveBeenCalledWith(path);
    expect(view.get<HTMLSelectElement>('[aria-label="商品"]').element.value).toBe("ci-seat");
    expect(view.get<HTMLInputElement>('[aria-label="数量"]').element.value).toBe("3");
    expect(view.get<HTMLTextAreaElement>('[name="purpose"]').element.value).toBe("研发席位");
    expect(view.text()).toContain("165.00");
    await view.get('[aria-label="数量"]').setValue(4);
    await view.findAll("button").find((b) => b.text() === "放弃修改并返回")!.trigger("click");
    expect(view.emitted("returnToConversation")).toEqual([[sid]]);
    expect(api.mock.calls.filter(([, init]) => init?.method)).toEqual([]);
  } finally {
    view.unmount();
  }
});

it("revises another request through its original endpoint without replacing the conversation draft", async () => {
  const source = {
    id: "previous-order", requester: "emp", status: "awaiting_approval",
    revision_scope: { payment_proof: "a".repeat(64), available: true, paid_cents: 16500 },
    snapshot: { procurement: { purpose: "旧申请用途", department_id: "front", quotes: [price] } },
  };
  const revised = { ...source, id: "revised-order" };
  const other = {...source, id: "other-order", revision_scope: {available:true, paid_cents:99000}};
  const originalEndpoint = `/v1/procurement/requests/${source.id}/revise`;
  const { api, view } = mountWorkspace({
    "GET /v1/procurement/requests": { items: [source, other] },
    [`GET /v1/approval-requests/${other.id}`]: other,
    [`GET /v1/procurement/requests/${other.id}/manual-reviews`]: {items:[]},
    [`GET /v1/approval-requests/${source.id}`]: source,
    [`GET /v1/approval-requests/${revised.id}`]: revised,
    [`GET /v1/procurement/requests/${source.id}/manual-reviews`]: { items: [] },
    "POST /v1/procurement/quote": price,
    [`POST ${originalEndpoint}`]: revised,
  });
  try {
    await flushPromises();
    const button = (label: string) => view.findAll("button").find((b) => b.isVisible() && b.text().startsWith(label))!;
    const purpose = () => view.findAll<HTMLTextAreaElement>('[name="purpose"]').find((field) => field.isVisible())!;
    await purpose().setValue("尚未保存的会话用途");
    await button(source.id).trigger("click");
    await flushPromises();
    await button("修改并重新报价").trigger("click");
    await flushPromises();
    expect(purpose().element.value).toBe("旧申请用途");
    await button("获取可信报价").trigger("click");
    await flushPromises();
    expect(button("确认报价并提交").attributes("disabled")).toBeUndefined();
    expect(button("保存并返回")).toBeUndefined();
    await button(other.id).trigger("click");
    await flushPromises();
    expect(view.get('[aria-label="修订金额核对"] p').text()).toContain("165.00");
    const revisionForm = view.findAll("form").find((f) => f.isVisible() && f.find('[name="purpose"]').exists())!;
    await revisionForm.trigger("submit");
    await flushPromises();
    const writes = api.mock.calls.filter(([, init]) => init?.method);
    expect(writes.map(([url]) => url)).toEqual(["/v1/procurement/quote", originalEndpoint]);
    expect(JSON.parse(String(writes[1][1]?.body)).purpose).toBe("旧申请用途");
    expect(JSON.parse(String(writes[1][1]?.body)).payment_proof).toBe(source.revision_scope.payment_proof);
    await button("放弃修改并返回").trigger("click");
    expect(purpose().element.value).toBe("尚未保存的会话用途");
  } finally {
    view.unmount();
    sessionStorage.removeItem("caseflow:p7:attempt:test:emp");
  }
});

it("saves the edited demand against the loaded version before returning", async () => {
  const edited = { ...draft, lines: [{ ...draft.lines[0], quantity: 4 }] };
  const { api, view } = mountWorkspace({
    [`PUT ${path}`]: { ...saved, version: 5, draft: edited },
  });
  try {
    await flushPromises();
    await view.get('[aria-label="数量"]').setValue(4);
    await view.findAll("button").find((b) => b.text() === "保存并返回")!.trigger("click");
    await flushPromises();
    const save = api.mock.calls.find(([, init]) => init?.method === "PUT");
    expect(save?.[0]).toBe(path);
    expect(JSON.parse(String(save?.[1]?.body))).toEqual({ expected_version: 4, draft: edited });
    expect(view.emitted("returnToConversation")).toEqual([[sid]]);
  } finally {
    view.unmount();
  }
});

it.each([false, true])("submits only on confirmation and recovers the original number (lost response: %s)", async (lostResponse) => {
  const detail = { id: "original-request", status: "awaiting_approval" };
  const result = { ...saved, version: 5, draft: null, request_ref: { kind: "approval", id: detail.id } };
  let committed = false;
  const { api, view } = mountWorkspace({
    [`GET ${path}`]: () => committed ? result : saved,
    [`POST ${path}/quote`]: price,
    [`POST ${path}/submit/lookup`]: result,
    [`POST ${path}/submit`]: () => {
      committed = true;
      if (lostResponse) throw new Error("response lost after commit");
      return result;
    },
    [`GET /v1/approval-requests/${detail.id}`]: detail,
    [`GET /v1/procurement/requests/${detail.id}/manual-reviews`]: { items: [] },
  });
  try {
    await flushPromises();
    const button = (name: string) => view.findAll("button").find((b) => b.text() === name)!;
    expect(button("确认报价并提交").attributes("disabled")).toBeDefined();
    await button("获取可信报价").trigger("click");
    await flushPromises();
    expect(api.mock.calls.filter(([, init]) => init?.method === "POST").map(([url]) => url)).toEqual([`${path}/quote`]);
    expect(button("确认报价并提交").attributes("disabled")).toBeUndefined();
    await view.get("form").trigger("submit");
    await flushPromises();
    expect(view.text()).toContain("原申请编号 original-request");
    expect(view.find("form").exists()).toBe(false);
    expect(api.mock.calls.filter(([url]) => url === `${path}/submit`)).toHaveLength(1);
    if (lostResponse) {
      const submit = api.mock.calls.find(([url]) => url === `${path}/submit`)!;
      const lookup = api.mock.calls.find(([url]) => url === `${path}/submit/lookup`)!;
      expect(lookup?.[1]).toEqual(submit[1]);
    }
  } finally {
    view.unmount();
  }
});

it("keeps a losing tab's edits, does not claim the winner's request, and fences writes", async () => {
  const result = { ...saved, version: 5, draft: null, request_ref: { kind: "approval", id: "other-tabs-order" } };
  let submitted = false;
  const { api, view } = mountWorkspace({
    [`GET ${path}`]: () => submitted ? result : saved,
    [`POST ${path}/quote`]: price,
    [`POST ${path}/submit`]: () => {
      submitted = true;
      throw new ApiError("会话已有更新", 409);
    },
  });
  try {
    await flushPromises();
    const button = (name: string) => view.findAll("button").find((b) => b.text() === name)!;
    await view.get('[name="purpose"]').setValue("本标签页不同的用途");
    await button("获取可信报价").trigger("click");
    await flushPromises();
    await view.get("form").trigger("submit");
    await flushPromises();
    expect(view.get<HTMLTextAreaElement>('[name="purpose"]').element.value).toBe("本标签页不同的用途");
    expect(view.get('[role="alert"]').text()).toContain("会话已有更新");
    expect(view.text()).not.toContain("other-tabs-order");
    expect(button("确认报价并提交").attributes("disabled")).toBeDefined();
    expect(button("保存并返回").attributes("disabled")).toBeDefined();
    expect(button("获取可信报价").attributes("disabled")).toBeDefined();
    expect(api.mock.calls.filter(([url]) => url === path)).toHaveLength(1);
  } finally {
    view.unmount();
  }
});
