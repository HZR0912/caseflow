import { flushPromises, mount } from "@vue/test-utils";
import { afterEach, expect, it, vi } from "vitest";
import StageTimeline from "../src/StageTimeline.vue";
import { ApiError } from "../src/session";

const row = {
  id: "one",
  requester: "employee",
  status: "awaiting_approval",
  plan_hash: "a".repeat(64),
  expires_at: "2099-01-01T00:00:00Z",
  expired: false,
  workflow_version: 2,
  snapshot: { plan: { steps: [] } },
};
const event = (id: number) => ({
  id,
  gate_id: "foundation",
  actor: "lead",
  status: "approved",
  summary: {},
  created_at: "2026-11-02T00:00:00Z",
});
afterEach(() => vi.useRealTimers());

it("同一申请详情替换保留已读事件，重复页去重并有序", async () => {
  vi.useFakeTimers();
  const api = vi
    .fn()
    .mockResolvedValueOnce({
      items: [event(1), event(2)],
      next_cursor: 2,
      has_more: false,
    })
    .mockResolvedValueOnce({
      items: [event(2), event(3), event(3)],
      next_cursor: 3,
      has_more: false,
    });
  const wrapper = mount(StageTimeline, { props: { selected: row, api } });
  await flushPromises();
  await wrapper.setProps({ selected: { ...row } });
  await flushPromises();
  expect(api.mock.calls[1][0]).toContain("after=2");
  expect(wrapper.findAll("li")).toHaveLength(3);
  expect(vi.getTimerCount()).toBe(1);
  wrapper.unmount();
});

it("资源撤权后清空事件并停止轮询，不把网络故障误作撤权", async () => {
  vi.useFakeTimers();
  const api = vi
    .fn()
    .mockResolvedValueOnce({
      items: [event(1)],
      next_cursor: 1,
      has_more: false,
    })
    .mockRejectedValueOnce(new Error("网络连接失败"))
    .mockRejectedValueOnce(
      new ApiError("已撤销", 403, "out_of_department_scope"),
    );
  const wrapper = mount(StageTimeline, { props: { selected: row, api } });
  await flushPromises();
  await vi.advanceTimersByTimeAsync(4000);
  expect(wrapper.findAll("li")).toHaveLength(1);
  expect(wrapper.text()).toContain("网络连接失败");
  await vi.advanceTimersByTimeAsync(15000);
  expect(wrapper.findAll("li")).toHaveLength(0);
  expect(wrapper.text()).toContain("已撤销");
  expect(vi.getTimerCount()).toBe(0);
  await wrapper.setProps({ selected: { ...row } });
  await flushPromises();
  expect(api).toHaveBeenCalledTimes(3);
  expect(vi.getTimerCount()).toBe(0);
  wrapper.unmount();
});

it("切换申请后迟到响应不能写入事件或重建旧轮询", async () => {
  vi.useFakeTimers();
  let resolveOld!: (value: unknown) => void;
  const api = vi
    .fn()
    .mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveOld = resolve;
        }),
    )
    .mockResolvedValueOnce({
      items: [event(2)],
      next_cursor: 2,
      has_more: false,
    });
  const wrapper = mount(StageTimeline, { props: { selected: row, api } });
  await wrapper.setProps({ selected: { ...row, id: "two" } });
  await flushPromises();
  resolveOld({
    items: [{ ...event(1), actor: "stale-secret" }],
    next_cursor: 1,
    has_more: false,
  });
  await flushPromises();
  expect(wrapper.text()).not.toContain("stale-secret");
  expect(wrapper.findAll("li")).toHaveLength(1);
  expect(vi.getTimerCount()).toBe(1);
  wrapper.unmount();
  expect(vi.getTimerCount()).toBe(0);
});

it("卸载期间的挂起请求返回后不重启轮询", async () => {
  vi.useFakeTimers();
  let resolve!: (value: unknown) => void;
  const api = vi.fn(
    () =>
      new Promise((done) => {
        resolve = done;
      }),
  );
  const wrapper = mount(StageTimeline, { props: { selected: row, api } });
  wrapper.unmount();
  resolve({ items: [event(1)], next_cursor: 1, has_more: false });
  await flushPromises();
  expect(vi.getTimerCount()).toBe(0);
});
