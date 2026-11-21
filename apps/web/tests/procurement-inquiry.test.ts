import { describe, expect, it, vi } from "vitest";
import { requestProcurementInquiry } from "../src/procurement-inquiry";

describe("procurement consultation", () => {
  it("carries only the confirmed SKU into a second read-only request", async () => {
    const first = {
      topic: "directory_price",
      status: "found",
      next_action: "none",
      item: { item_id: "ci-seat", name: "持续集成席位" },
      quantity: 1,
      unit_price_cents: 5500,
      estimate_cents: 5500,
      currency: "CNY",
    };
    const second = { ...first, quantity: 2, estimate_cents: 11000 };
    const write = vi.fn().mockResolvedValueOnce(first).mockResolvedValueOnce(second);
    const result = await requestProcurementInquiry(write, {
      topic: "directory_price",
      text: "ci-seat 多少钱",
    });
    expect(result).toEqual(first);
    if (result.status !== "found" || result.topic !== "directory_price") throw new Error("price");
    await expect(
      requestProcurementInquiry(write, {
        topic: "directory_price",
        text: "那两席呢",
        item_id: result.item.item_id,
      }),
    ).resolves.toEqual(second);
    expect(write.mock.calls).toEqual([
      ["/v1/assistant/inquiries", { topic: "directory_price", text: "ci-seat 多少钱" }],
      ["/v1/assistant/inquiries", { topic: "directory_price", text: "那两席呢", item_id: "ci-seat" }],
    ]);
  });

  it("uses the same consultation endpoint for a fresh stock check and policy retrieval", async () => {
    const stock = {
      topic: "reusable_license",
      status: "incomplete",
      next_action: "ask",
    };
    const policy = { topic: "policy", status: "empty", next_action: "none" };
    const write = vi.fn().mockResolvedValueOnce(stock).mockResolvedValueOnce(policy);
    const stockQuery = {
      topic: "reusable_license",
      text: "ci-seat 有空席吗",
      item_id: "ci-seat",
    } as const;
    const policyQuery = { topic: "policy", text: "月球花卉采购制度" } as const;

    await expect(requestProcurementInquiry(write, stockQuery)).resolves.toEqual(stock);
    await expect(requestProcurementInquiry(write, policyQuery)).resolves.toEqual(policy);
    expect(write.mock.calls).toEqual([
      ["/v1/assistant/inquiries", stockQuery],
      ["/v1/assistant/inquiries", policyQuery],
    ]);
  });
});
