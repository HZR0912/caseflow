import { flushPromises, mount } from "@vue/test-utils";
import { expect, it, vi } from "vitest";
import ProcurementPanel from "../src/ProcurementPanel.vue";

it("shows which product still needs a quantity and returns to the original conversation", async () => {
  const id = "bfe4eead-0a02-4c88-b49d-4296cc37ebab";
  const path = `/v1/assistant/conversations/${id}/procurement-workspace`;
  const api = vi.fn(async (url: string, init?: RequestInit) => {
    const routes: Record<string, unknown> = {
      [path]: { version: 4, draft: null, request_ref: null, pending_quantity_item_ids: ["code-seat"] },
      "/v1/procurement/capabilities": { can_create: true },
      "/v1/procurement/catalog": { items: [{ item_id: "code-seat", name: "代码托管席位" }] },
      "/v1/procurement/people": { items: [], department_id: "front" },
      "/v1/procurement/threshold": { threshold_cents: 500000 },
      "/v1/procurement/available-licenses": { items: [] },
      "/v1/procurement/requests": { items: [] },
    };
    if (init?.method || !(url in routes)) throw new Error(`unexpected ${init?.method || "GET"} ${url}`);
    return routes[url];
  });
  const view = mount(ProcurementPanel, {
    props: { api, identity: { tenant: "test", id: "emp" }, conversationId: id },
  });
  try {
    await flushPromises();
    expect(view.get('[aria-label="对话采购草稿"]').text()).toContain("尚待填写数量：代码托管席位");
    expect(view.text()).not.toContain("当前没有可在工作台继续的草稿");
    expect(view.text()).not.toContain("获取可信报价");
    await view.findAll("button").find((node) => node.text() === "返回原会话")!.trigger("click");
    expect(view.emitted("returnToConversation")).toEqual([[id]]);
  } finally {
    view.unmount();
  }
});

it("keeps multi-item quotes ordered, includes reuse-only rows, and invalidates on any edit", async () => {
  const id = "bfe4eead-0a02-4c88-b49d-4296cc37ebab";
  const path = `/v1/assistant/conversations/${id}/procurement-workspace`;
  const lines = [
    { item_id: "ci-seat", quantity: 1, assignee_ids: ["emp"], reuse: true },
    { item_id: "design-seat", quantity: 2, assignee_ids: ["emp", "peer"] },
  ];
  const draft = { lines, purpose: "研发工具", budget_cents: 600000, assignment_intent: "assign_now" };
  const price = {
    lines: [
      { item_id: "ci-seat", quantity: 1, reuse: 1, purchase: 0, quote: null },
      { item_id: "design-seat", quantity: 2, reuse: 0, purchase: 2,
        quote: { quote: "signed-design", quote_id: "design-quote", item_id: "design-seat",
          quantity: 2, total_cents: 519800, valid_until: "2027-11-03T00:00:00Z" } },
    ],
    total_cents: 519800,
    allocation_digest: "a".repeat(64),
  };
  const api = vi.fn(async (url: string, init?: RequestInit) => {
    if (url === path + "/submit") throw new Error("response lost");
    const routes: Record<string, unknown> = {
      [path]: { version: 4, draft, structured: true, request_ref: null },
      [path + "/quote"]: price,
      [path + "/submit/lookup"]: { version: 5, draft: null, request_ref: { kind: "approval", id: "p7" } },
      "/v1/procurement/capabilities": { can_create: true },
      "/v1/procurement/catalog": { items: lines.map((line) => ({ ...line, name: line.item_id })) },
      "/v1/procurement/people": { items: ["emp", "peer"].map((id) => ({ id, department_id: "front" })), department_id: "front" },
      "/v1/procurement/threshold": { threshold_cents: 500000 },
      "/v1/procurement/available-licenses": { items: [] },
      "/v1/procurement/requests": { items: [] },
      "/v1/approval-requests/p7": { id: "p7", status: "awaiting_approval" },
      "/v1/procurement/requests/p7/manual-reviews": { items: [] },
    };
    if (!(url in routes)) throw new Error(`unexpected ${init?.method || "GET"} ${url}`);
    return routes[url];
  });
  const view = mount(ProcurementPanel, {
    props: { api, identity: { tenant: "test", id: "emp" }, conversationId: id },
  });
  try {
    const button = (name: string) => view.findAll("button").find((node) => node.text() === name)!;
    await flushPromises();
    expect(view.findAll<HTMLSelectElement>('[aria-label="商品"]').map((row) => row.element.value))
      .toEqual(["ci-seat", "design-seat"]);
    expect(button("删除此行")).toBeUndefined();
    await button("获取可信报价").trigger("click");
    await flushPromises();
    expect(view.text()).toContain("复用 1 席 · 新购 0 席");
    expect(view.text()).toContain("design-quote");
    expect(button("确认报价并提交").attributes("disabled")).toBeUndefined();
    const second = view.findAll('[aria-label="数量"]')[1];
    await second.setValue(3);
    await second.setValue(2);
    expect(button("确认报价并提交").attributes("disabled")).toBeDefined();
    await button("获取可信报价").trigger("click");
    await flushPromises();
    await view.get("form").trigger("submit");
    await flushPromises();
    const submit = api.mock.calls.find(([url]) => url === path + "/submit")![1];
    const lookup = api.mock.calls.find(([url]) => url === path + "/submit/lookup")![1];
    expect(JSON.parse(String(submit?.body))).toMatchObject({
      draft, expected_total_cents: 519800, quotes: [null, "signed-design"],
      allocation_digest: "a".repeat(64),
    });
    expect(lookup).toEqual(submit);
    expect(view.text()).toContain("原申请编号 p7");
  } finally {
    view.unmount();
  }
});
