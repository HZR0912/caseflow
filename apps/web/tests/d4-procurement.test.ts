import { mount, flushPromises } from "@vue/test-utils";
import { it, expect, vi } from "vitest";
import ProcurementAssistant from "../src/ProcurementAssistant.vue";
import Outcome from "../src/ProcurementOutcome.vue";

it("restores a saved draft and applies an explicit conversational quantity update", async () => {
  const api = vi.fn(async () => ({
    people: [],
    catalog: [{ item_id: "ci-seat", name: "CI" }],
    licenses: [],
    requests: [],
  }));
  const w = mount(ProcurementAssistant, {
    props: {
      api,
      conversation: {
        id: "s",
        version: 3,
        submissions: [],
        turns: [
          {
            version: 1,
            facts: {
              procurement_draft: JSON.stringify({
                purpose: "研发",
                lines: [
                  {
                    item_id: "ci-seat",
                    quantity: 1,
                    assignee_ids: ["a"],
                    reuse: true,
                  },
                ],
              }),
            },
          },
          { version: 3, content: "数量改为两位" },
        ],
      },
    },
  });
  await flushPromises();
  expect((w.get("input[type=number]").element as HTMLInputElement).value).toBe(
    "2",
  );
  expect(api.mock.calls).toHaveLength(1);
  w.unmount();
});

it("requires explicit people and obtains a new quote before immutable preview", async () => {
  const api = vi.fn(async (path: string) => {
    if (path.endsWith("/procurement-options"))
      return {
        people: [{ id: "a", department_id: "front" }],
        catalog: [{ item_id: "design-seat", name: "Design", vendor: "Corp" }],
        licenses: [],
        requests: [],
      };
    if (path.endsWith("/turns")) return { version: 2 };
    if (path.endsWith("/quote"))
      return { quote: "signed-test-quote", total_cents: 5500 };
    return {};
  });
  const w = mount(ProcurementAssistant, {
    props: {
      api,
      conversation: {
        id: "s",
        version: 1,
        turns: [{ content: "为一位同事准备设计工具" }],
        submissions: [],
      },
    },
  });
  await flushPromises();
  const prepare = () =>
    w.findAll("button").find((b) => b.text() === "取得报价并预演新方案")!;
  await prepare().trigger("click");
  await flushPromises();
  expect(w.get("[role=alert]").text()).toContain("请确认用途");
  expect(api.mock.calls.filter(([p]) => p.endsWith("/proposals"))).toHaveLength(
    0,
  );
  await w.get("select[multiple]").setValue(["a"]);
  await prepare().trigger("click");
  await flushPromises();
  expect(api.mock.calls.map(([p]) => p).slice(-3)).toEqual([
    "/v1/assistant/conversations/s/turns",
    "/v1/procurement/quote",
    "/v1/assistant/conversations/s/proposals",
  ]);
  expect(w.emitted("changed")).toHaveLength(1);
});

it("never calls partial or unknown delivery successful", () => {
  const w = mount(Outcome, {
    props: {
      result: {
        status: "partially_delivered",
        delivered_seats: 1,
        expected_seats: 2,
        unknown_steps: ["order_2"],
      },
    },
  });
  expect(w.text()).toContain("未报告办理成功");
  expect(w.text()).toContain("结果未知");
  expect(w.text()).toContain("1 / 2");
});
