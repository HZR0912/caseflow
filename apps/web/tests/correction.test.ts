import { flushPromises, mount } from "@vue/test-utils";
import { expect, it, vi } from "vitest";
import CorrectionPanel from "../src/CorrectionPanel.vue";

it("退回与拒绝使用不同接口，丢响应时保留相同操作键、版本与字段", async () => {
  const api = vi
    .fn()
    .mockRejectedValueOnce(new Error("response lost"))
    .mockResolvedValueOnce({});
  const wrapper = mount(CorrectionPanel, {
    props: {
      record: { id: "original", plan_hash: "h", current_gate: "procurement" },
      kind: "approval",
      canReturn: true,
      requester: false,
      api,
    },
  });
  await wrapper.get("textarea").setValue("请补费用归属");
  await wrapper.get("input").setValue("department_id,purpose");
  await wrapper.get("form").trigger("submit");
  await flushPromises();
  await wrapper.get("form").trigger("submit");
  await flushPromises();
  expect(api.mock.calls[0][0]).toBe(
    "/v1/approval-requests/original/return-for-correction",
  );
  expect(api.mock.calls[1]).toEqual(api.mock.calls[0]);
  expect(JSON.parse(api.mock.calls[0][1].body)).toMatchObject({
    source_version: "h",
    reason: "请补费用归属",
    fields: ["department_id", "purpose"],
  });
  expect(wrapper.emitted("refresh")).toHaveLength(1);
  wrapper.unmount();
});

it("切换申请后丢弃旧退回响应并清空旧字段", async () => {
  let finish!: (value: unknown) => void;
  const api = vi.fn(
    () =>
      new Promise((resolve) => {
        finish = resolve;
      }),
  );
  const wrapper = mount(CorrectionPanel, {
    props: {
      record: { id: "old", plan_hash: "h", current_gate: "foundation" },
      kind: "approval",
      canReturn: true,
      requester: false,
      api,
    },
  });
  await wrapper.get("textarea").setValue("旧申请的原因");
  await wrapper.get("input").setValue("purpose");
  await wrapper.get("form").trigger("submit");
  await wrapper.setProps({
    record: { id: "new", plan_hash: "h", current_gate: "foundation" },
  });
  finish({});
  await flushPromises();
  expect(wrapper.emitted("refresh")).toBeUndefined();
  expect((wrapper.get("textarea").element as HTMLTextAreaElement).value).toBe(
    "",
  );
  expect((wrapper.get("input").element as HTMLInputElement).value).toBe("");
  wrapper.unmount();
});

it("人员补正结果按服务器关联打开具体版本", async () => {
  const wrapper = mount(CorrectionPanel, {
    props: {
      record: {
        id: "parent",
        corrections: [{ id: "c", result_id: "successor", fields: ["purpose"] }],
      },
      kind: "personnel",
      canReturn: false,
      requester: true,
      api: vi.fn(),
    },
  });
  await wrapper.get("button").trigger("click");
  expect(wrapper.emitted("open")).toEqual([["successor"]]);
  expect(wrapper.find('a[href="#personnel"]').exists()).toBe(false);
  wrapper.unmount();
});
