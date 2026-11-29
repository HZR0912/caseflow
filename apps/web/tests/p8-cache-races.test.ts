// Controlled promises prove UI races only; backend authorization uses isolated integration tests.
import { flushPromises, mount } from "@vue/test-utils";
import { afterEach, expect, it, vi } from "vitest";
import ReconciliationPanel from "../src/ReconciliationPanel.vue";
import { token, capabilities, ApiError } from "../src/session";

afterEach(() => {
  token.value = "";
  capabilities.value = {};
});

it("旧身份迟到的对账结果不回填新身份，也不发状态事件", async () => {
  token.value = "old";
  let finish!: (v: unknown) => void;
  const api = vi
    .fn()
    .mockImplementationOnce(() => new Promise((r) => (finish = r)))
    .mockResolvedValue({
      status: "not_required",
      latest_evidence: null,
      resolution: null,
      events: [],
    });
  const w = mount(ReconciliationPanel, {
    props: {
      requestId: "request",
      executionStatus: "failed",
      canReconcile: true,
      canResolve: true,
      api,
    },
  });
  token.value = "new";
  await flushPromises();
  finish({
    status: "closed",
    resolution: { reason: "old-secret" },
    events: [],
  });
  await flushPromises();
  expect(w.text()).not.toContain("old-secret");
  expect(w.emitted("closed")).toBeUndefined();
  expect(w.emitted("state")).toEqual([["not_required"]]);
  w.unmount();
});

it("核对过程中资源撤权清除原证据和结案动作", async () => {
  const api = vi
    .fn()
    .mockResolvedValueOnce({
      status: "open",
      resolution: null,
      events: [],
      latest_evidence: {
        id: "evidence",
        journal_hash: "hash",
        observed_at: "2026-11-02",
        expires_at: "2026-11-03",
        items: [
          {
            step_id: "sensitive-resource",
            operation: "test",
            state: "changed",
          },
        ],
        can_accept_observed_state: true,
        can_confirm_compensated: false,
      },
    })
    .mockRejectedValue(new ApiError("资源权限已撤销", 403));
  const w = mount(ReconciliationPanel, {
    props: {
      requestId: "request",
      executionStatus: "failed",
      canReconcile: true,
      canResolve: true,
      api,
    },
  });
  await flushPromises();
  expect(w.text()).toContain("sensitive-resource");
  await w
    .findAll("button")
    .find((b) => b.text() === "核对供应方实际结果")!
    .trigger("click");
  await flushPromises();
  expect(w.text()).not.toContain("sensitive-resource");
  expect(w.text()).toContain("资源权限已撤销");
  expect(w.find("select").exists()).toBe(false);
  w.unmount();
});

it("卸载后迟到读取不能广播原申请状态", async () => {
  let finish!: (v: unknown) => void;
  const api = vi.fn(() => new Promise((r) => (finish = r)));
  const w = mount(ReconciliationPanel, {
    props: {
      requestId: "request",
      executionStatus: "failed",
      canReconcile: true,
      canResolve: true,
      api,
    },
  });
  w.unmount();
  finish({ status: "closed" });
  await flushPromises();
  expect(w.emitted("state")).toBeUndefined();
});
