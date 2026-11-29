import { flushPromises, mount } from "@vue/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";
import AssetOperationPanel from "../src/AssetOperationPanel.vue";

const identity = { id: "operator", tenant: "front" };
afterEach(() => {
  vi.useRealTimers();
  sessionStorage.clear();
});
describe("阶段资产操作", () => {
  it("不完整盘点阻止提交", () => {
    const wrapper = mount(AssetOperationPanel, {
      props: { identity, snapshot: { complete: false }, api: vi.fn() },
    });
    expect(wrapper.text()).toContain("四系统盘点尚未完整");
    expect(wrapper.findAll("button")).toHaveLength(0);
    wrapper.unmount();
  });
  it("刷新恢复真实关口、版本及收据，撤权后清除", async () => {
    vi.useFakeTimers();
    sessionStorage.setItem("caseflow-asset-request:front:operator", "saved");
    let revoked = false;
    const api = vi.fn(async (path: string) => {
      if (revoked) throw new Error("subject_inactive");
      return path.endsWith("/effects")
        ? {
            items: [
              {
                receipt_key: "cf7:once",
                operation: "code.transfer_owner",
                resource_id: "repository:one",
                after_version: "observed-after",
                changes: [{ before: "original", after: "received" }],
              },
            ],
          }
        : {
            id: "saved",
            status: "awaiting_approval",
            current_gate: "access",
            candidate_ids: ["security"],
          };
    });
    const wrapper = mount(AssetOperationPanel, {
      props: { identity, snapshot: null, api },
    });
    await flushPromises();
    expect(wrapper.text()).toContain("access");
    expect(wrapper.text()).toContain("security");
    expect(wrapper.text()).toContain("cf7:once");
    expect(wrapper.text()).toContain("observed-after");
    revoked = true;
    await vi.advanceTimersByTimeAsync(3000);
    await flushPromises();
    expect(wrapper.text()).toContain("subject_inactive");
    expect(wrapper.text()).not.toContain("repository:one");
    wrapper.unmount();
  });
  it.each(["preview", "submit"])(
    "切换身份后忽略在途 %s 的旧响应",
    async (pending) => {
      const resources = [
        { id: "repository:one", resource_type: "repository", version: "v1" },
        { id: "membership:one", resource_type: "membership", version: "v1" },
        {
          id: "account:one",
          resource_type: "account",
          version: "v1",
          facts: { external_id: "one" },
        },
      ];
      let finish!: (value: any) => void;
      const api = vi.fn((path: string): Promise<any> => {
        if (
          (pending === "preview" && path.endsWith("/preview")) ||
          (pending === "submit" && path === "/v1/assets/operations")
        )
          return new Promise((resolve) => {
            finish = resolve;
          });
        return Promise.resolve({
          confirmation_digest: "plan",
          auto_confirmation: "confirmation",
        });
      });
      const wrapper = mount(AssetOperationPanel, {
        props: {
          identity,
          snapshot: {
            id: "inventory",
            person_id: "target",
            complete: true,
            systems: { code: { items: resources } },
          },
          api,
        },
      });
      const selects = wrapper.findAll("select");
      await selects[0].setValue("repository:one");
      await selects[1].setValue("membership:one");
      await selects[2].setValue("one");
      await wrapper.find("input").setValue("receiver");
      await wrapper.findAll("button")[0].trigger("click");
      await flushPromises();
      if (pending === "submit")
        await wrapper.findAll("button")[1].trigger("click");
      await wrapper.setProps({
        identity: { id: "new-operator", tenant: "another" },
      });
      finish(
        pending === "preview"
          ? { confirmation_digest: "old", auto_confirmation: "old" }
          : { id: "old-private-request" },
      );
      await flushPromises();
      expect(wrapper.text()).not.toContain("确认并提交双关口自动办理");
      expect(wrapper.text()).not.toContain("old-private-request");
      expect(
        sessionStorage.getItem("caseflow-asset-request:another:new-operator"),
      ).toBeNull();
      wrapper.unmount();
    },
  );
});
