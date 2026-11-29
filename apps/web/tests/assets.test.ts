import { flushPromises, mount } from "@vue/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";
import AssetInventoryPanel from "../src/AssetInventoryPanel.vue";

const identity = { id: "emp", tenant: "test" };
const system = {
  status: "unknown",
  complete: false,
  pages: 2,
  observed_at: "2026-10-28",
  unknown_reasons: ["missing_mapping"],
  items: [],
};
const snapshot = {
  id: "saved-snapshot",
  status: "partial",
  updated_at: "2026-10-28",
  systems: {
    identity: {
      ...system,
      items: [
        {
          id: "account:protected",
          resource_type: "account",
          protected: true,
          protection_reasons: ["emergency"],
          unknown_reasons: ["session_inventory_unknown"],
          facts: { active: true },
          version: "v1",
        },
      ],
    },
    code: system,
    ticket: system,
    money: system,
  },
};
afterEach(() => vi.useRealTimers());
describe("受限资产盘点", () => {
  it("确认无账号显示已确认没有，不混作缺少映射", async () => {
    const empty = {
      ...system,
      status: "complete",
      complete: true,
      unknown_reasons: [],
    };
    const api = vi.fn(async (path: string) =>
      path.endsWith("/subjects")
        ? { items: [{ id: "emp", department_id: "front" }] }
        : {
            ...snapshot,
            status: "complete",
            systems: {
              identity: empty,
              code: empty,
              ticket: empty,
              money: empty,
            },
          },
    );
    const wrapper = mount(AssetInventoryPanel, { props: { api, identity } });
    await flushPromises();
    expect(wrapper.text().match(/已确认范围内没有资源/g)).toHaveLength(4);
    expect(wrapper.text()).not.toContain("缺少已确认的人员账号映射");
    wrapper.unmount();
  });
  it("刷新恢复快照并展示保护项、未知和非全局一致性", async () => {
    const api = vi.fn(async (path: string) =>
      path.endsWith("/subjects")
        ? { items: [{ id: "emp", department_id: "front" }] }
        : snapshot,
    );
    const wrapper = mount(AssetInventoryPanel, { props: { api, identity } });
    await flushPromises();
    expect(wrapper.text()).toContain("saved-snapshot");
    expect(wrapper.text()).toContain("受保护");
    expect(wrapper.text()).toContain("缺少已确认的人员账号映射");
    expect(wrapper.text()).toContain("无全局一致快照");
    await wrapper
      .findAll("button")
      .find((b) => b.text() === "开始只读盘点")!
      .trigger("click");
    await flushPromises();
    expect(api).toHaveBeenCalledWith(
      "/v1/assets/inventories",
      expect.objectContaining({
        method: "POST",
        body: JSON.stringify({ person_id: "emp", page_size: 50 }),
      }),
    );
    wrapper.unmount();
  });
  it("轮询撤权后清除已显示资源", async () => {
    vi.useFakeTimers();
    let revoked = false;
    const api = vi.fn(async (path: string) => {
      if (revoked) throw new Error("subject_inactive");
      return path.endsWith("/subjects")
        ? { items: [{ id: "emp", department_id: "front" }] }
        : snapshot;
    });
    const wrapper = mount(AssetInventoryPanel, { props: { api, identity } });
    await flushPromises();
    expect(wrapper.text()).toContain("account:protected");
    revoked = true;
    await vi.advanceTimersByTimeAsync(3000);
    await flushPromises();
    expect(wrapper.text()).toContain("subject_inactive");
    expect(wrapper.text()).not.toContain("account:protected");
    wrapper.unmount();
  });
  it("身份切换立即丢弃旧快照", async () => {
    const api = vi.fn(async (path: string) =>
      path.endsWith("/subjects") ? { items: [] } : snapshot,
    );
    const wrapper = mount(AssetInventoryPanel, { props: { api, identity } });
    await flushPromises();
    api.mockRejectedValue(new Error("inventory_scope_forbidden"));
    await wrapper.setProps({ identity: { id: "other", tenant: "other" } });
    await flushPromises();
    expect(wrapper.text()).not.toContain("account:protected");
    wrapper.unmount();
  });
});
