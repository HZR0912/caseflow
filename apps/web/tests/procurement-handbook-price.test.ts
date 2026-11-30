import { flushPromises, mount } from "@vue/test-utils";
import { expect, it, vi } from "vitest";
import Assistant from "../src/AssistantConversation.vue";
import { capabilityFixture, employeeBusinesses } from "./capability-fixture";

const first = "CI 席位多少钱？先别提交。";
const total = "两席合计呢？";

it.each([true, false])(
  "keeps the handbook total follow-up in read-only consultation (first product found: %s)",
  async (found) => {
    const inquiries = "/v1/assistant/inquiries";
    const api = vi.fn(async (path: string, init?: RequestInit) => {
      if (!init?.method)
        return { items: [], assistant_model: { available: true } };
      if (path !== inquiries) throw new Error(`Unexpected request: ${path}`);
      if (!found)
        return {
          topic: "directory_price",
          status: "empty",
          next_action: "none",
        };
      const { text } = JSON.parse(String(init.body));
      return {
        topic: "directory_price",
        status: "found",
        next_action: "none",
        item: { item_id: "ci-seat", name: "持续集成席位" },
        quantity: text === first ? 1 : 2,
        unit_price_cents: 5500,
        estimate_cents: text === first ? 5500 : 11000,
        currency: "CNY",
      };
    });
    const page = mount(Assistant, {
      props: {
        api,
        capabilities: capabilityFixture({ businesses: employeeBusinesses }),
      },
    });
    try {
      await flushPromises();
      const reply = () =>
        page.get('[aria-label="采购咨询记录"] [role="status"]').text();
      for (const [text, expected] of [
        [first, "目录单价 ¥55.00"],
        [total, "2 席估算 ¥110.00"],
      ]) {
        await page.get('textarea[aria-label="直接说要办的事"]').setValue(text);
        await page.get("form").trigger("submit");
        await flushPromises();
        expect(reply()).toContain(found ? expected : "没有查到匹配的目录商品");
      }
      const posts = api.mock.calls.filter(
        ([, init]) => init?.method === "POST",
      );
      expect(
        posts.map(([path, init]) => [path, JSON.parse(String(init?.body))]),
      ).toEqual([
        [inquiries, { topic: "directory_price", text: first }],
        [
          inquiries,
          {
            topic: "directory_price",
            text: total,
            ...(found ? { item_id: "ci-seat" } : {}),
          },
        ],
      ]);
      expect(page.emitted("select")).toBeUndefined();
    } finally {
      page.unmount();
    }
  },
);
