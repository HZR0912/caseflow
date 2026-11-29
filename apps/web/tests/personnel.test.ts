import { flushPromises, mount } from "@vue/test-utils";
import { describe, expect, it, vi } from "vitest";
import PersonnelPanel from "../src/PersonnelPanel.vue";
// Real HTTP submission projection from p8-offboarding-correction-executed-6096e72845;
// only request/event IDs and observation time are normalized.
import personnelProjection from "./fixtures/personnel-waiting-hr.json";

const identity = { id: "emp", role: "employee", tenant: "test" };
it("人员申请深链读取协调对象，卸载后的目录响应不再触发详情", async () => {
  let finish!: (value: any) => void;
  const api = vi.fn(async (path: string) =>
    path.endsWith("/requests")
      ? await new Promise((resolve) => {
          finish = resolve;
        })
      : { items: [] },
  );
  const wrapper = mount(PersonnelPanel, {
    props: { api, identity, initialRequestId: "coordination-id" },
  });
  await flushPromises();
  wrapper.unmount();
  finish({ items: [{ id: "coordination-id" }] });
  await flushPromises();
  expect(
    api.mock.calls.some(([path]) => path.endsWith("/requests/coordination-id")),
  ).toBe(false);
});
it("人员申请深链不将协调 ID 填入目标人员字段", async () => {
  const api = vi.fn(async (path: string) =>
    path.endsWith("/requests/coordination-id")
      ? { ...structuredClone(personnelProjection), id: "coordination-id" }
      : { items: [{ id: "coordination-id", person_id: "emp" }] },
  );
  const wrapper = mount(PersonnelPanel, {
    props: { api, identity, initialRequestId: "coordination-id" },
  });
  await flushPromises();
  expect(api).toHaveBeenCalledWith("/v1/personnel/requests/coordination-id");
  expect(
    (wrapper.get('[name="target_person_id"]').element as HTMLInputElement)
      .value,
  ).toBe("emp");
  expect(wrapper.find(".personnel-detail").exists()).toBe(true);
  wrapper.unmount();
});
describe("人员变动业务入口", () => {
  it("展示受控交接名称和前后值，刷新后同步清除顶层及逐项旧联系人", async () => {
    vi.useFakeTimers();
    let revoked = false;
    const api = vi.fn(async (path: string) => {
      if (path.endsWith("/requests"))
        return {
          items: [
            { id: "projection", person_id: "emp", status: "partial_complete" },
          ],
        };
      if (path.endsWith("/temporary-grants")) return { items: [] };
      return {
        ...structuredClone(personnelProjection),
        id: "projection",
        status: "partial_complete",
        inventory_summary: [
          {
            system: "code",
            status: "complete",
            count: 2,
            version: "opaque-version",
          },
        ],
        followup: {
          candidate_ids: revoked ? [] : ["hr"],
          status: revoked ? "pending_assignment" : "qualified_contacts",
        },
        checklist: [
          {
            system: "code",
            system_label: "代码仓库",
            resource_id: "repository:opaque-id",
            object_name: "前端产品仓库",
            destination: "transfer",
            execution_status: "confirmed",
            responsible_person: "hr",
            business_changes: [
              {
                basis: "receipt",
                label: "仓库负责人",
                before: "张三",
                after: "李四",
              },
            ],
          },
          {
            system: "money",
            resource_id: "subscription:one",
            destination: "pending_disposal",
            execution_status: "pending_disposal",
            reason: "subscription_requires_separate_action",
            responsible_person: revoked ? null : "hr",
          },
        ],
      };
    });
    const wrapper = mount(PersonnelPanel, { props: { api, identity } });
    try {
      await flushPromises();
      await wrapper.get(".personnel-row").trigger("click");
      await flushPromises();
      expect(wrapper.text()).toContain("前端产品仓库");
      const inventory = wrapper.get('[aria-label="四系统盘点完整性"]');
      expect(inventory.get("p").text()).toContain("代码仓库 · 盘点完成");
      expect(inventory.get("p").text()).not.toContain("opaque-version");
      expect(inventory.get("details").attributes("open")).toBeUndefined();
      expect(inventory.get("details").text()).toContain("opaque-version");
      expect(wrapper.text()).toContain(
        "原收据已确认 · 仓库负责人：张三 → 李四",
      );
      expect(wrapper.get('[aria-label="当前可联系处理人"]').text()).toContain(
        "可联系处理人：hr",
      );
      revoked = true;
      await vi.advanceTimersByTimeAsync(3500);
      await flushPromises();
      expect(wrapper.get('[aria-label="当前可联系处理人"]').text()).toContain(
        "待配置或指派合格处理人",
      );
      expect(wrapper.text()).not.toContain("可联系处理人：hr");
      expect(wrapper.text()).toContain("办理时确认人：hr");
      expect(wrapper.text()).toContain("待指派合格处理人");
      expect(wrapper.find("pre").exists()).toBe(false);
    } finally {
      wrapper.unmount();
      vi.useRealTimers();
    }
  });
  it.each([true, false])(
    "完整可读列表撤权阻止迟到详情回填，之前已展示=%s",
    async (initiallyVisible) => {
      vi.useFakeTimers();
      let visible = true;
      let delayed = !initiallyVisible;
      let finish!: (value: unknown) => void;
      const row = structuredClone(personnelProjection);
      const api = vi.fn(async (path: string) => {
        if (path.endsWith("/requests"))
          return {
            items: visible
              ? [
                  {
                    id: row.id,
                    person_id: row.target_person_id,
                    status: row.status,
                  },
                ]
              : [],
          };
        if (path.endsWith("/temporary-grants")) return { items: [] };
        if (path.endsWith("/" + row.id)) {
          if (delayed)
            return await new Promise((resolve) => {
              finish = resolve;
            });
          return row;
        }
        throw new Error("unexpected path " + path);
      });
      const wrapper = mount(PersonnelPanel, { props: { api, identity } });
      try {
        await flushPromises();
        await wrapper.get(".personnel-row").trigger("click");
        await flushPromises();
        expect(wrapper.find(".personnel-detail").exists()).toBe(
          initiallyVisible,
        );
        if (initiallyVisible) {
          delayed = true;
          await vi.advanceTimersByTimeAsync(3000);
          await flushPromises();
        }
        expect(finish).toBeTypeOf("function");
        visible = false;
        await vi.advanceTimersByTimeAsync(3000);
        await flushPromises();
        expect(wrapper.find(".personnel-detail").exists()).toBe(false);
        expect(wrapper.text()).toContain("已不在当前可读范围");
        finish(row);
        await flushPromises();
        expect(wrapper.find(".personnel-detail").exists()).toBe(false);
        expect(wrapper.find(".personnel-row").exists()).toBe(false);
      } finally {
        wrapper.unmount();
        vi.useRealTimers();
      }
    },
  );
  it("员工表单提交可信人员引用、限定自动意图和明确上海时间", async () => {
    const api = vi.fn(async (path: string, init?: RequestInit) => {
      if (path.endsWith("/preview"))
        return {
          business_type: "offboarding",
          confirmation: "confirmed",
          confirmed_input: JSON.parse(init!.body as string),
        };
      if (init?.method === "POST")
        return {
          id: "p6",
          required_recipients: [],
          recipients: [],
          events: [],
          checklist: [],
        };
      if (path.endsWith("/p6"))
        return {
          id: "p6",
          target_person_id: "emp",
          status: "waiting_hr",
          required_recipients: [],
          recipients: [],
          events: [],
          checklist: [],
        };
      return { items: [] };
    });
    const wrapper = mount(PersonnelPanel, { props: { api, identity } });
    await flushPromises();
    await wrapper
      .find('input[type="datetime-local"]')
      .setValue("2026-11-02T09:30");
    await wrapper.find("textarea").setValue("本人申请离职");
    await wrapper.find("form").trigger("submit");
    await flushPromises();
    expect(api.mock.calls.some(([path]) => path.endsWith("/preview"))).toBe(
      true,
    );
    await wrapper.find("form").trigger("submit");
    await flushPromises();
    const call = api.mock.calls.find(
      ([path, init]) => path.endsWith("/requests") && init?.method === "POST",
    )!;
    expect(call[0]).toBe("/v1/personnel/requests");
    expect(JSON.parse(call[1]!.body as string)).toMatchObject({
      business_type: "offboarding",
      target_person_id: "emp",
      auto_execute: true,
      proposed_effective_at: "2026-11-02T01:30:00.000Z",
    });
    expect(wrapper.text()).not.toContain("HR 确认人员与生效时间");
    wrapper.unmount();
  });
  it("撤权轮询失败后清空旧清单和资源", async () => {
    const api = vi.fn(async (path: string) =>
      path.endsWith("/requests")
        ? {
            items: [
              { id: "p6", person_id: "emp", status: "waiting_receivers" },
            ],
          }
        : path.endsWith("/p6")
          ? {
              id: "p6",
              target_person_id: "emp",
              required_recipients: [],
              recipients: [],
              checklist: [{ system: "code", resource_id: "sensitive-repo" }],
              events: [],
            }
          : { items: [] },
    );
    const wrapper = mount(PersonnelPanel, { props: { api, identity } });
    await flushPromises();
    await wrapper.find(".personnel-row").trigger("click");
    await flushPromises();
    expect(wrapper.text()).toContain("sensitive-repo");
    api.mockRejectedValue(new Error("subject_inactive"));
    await wrapper.find('button[aria-label="刷新"]').trigger("click");
    await flushPromises();
    expect(wrapper.text()).not.toContain("sensitive-repo");
    expect(wrapper.find('[role="alert"]').text()).toContain("subject_inactive");
    wrapper.unmount();
  });
  it("区分收据确认与订阅待处置，并携带原版本提交续期", async () => {
    const api = vi.fn(async (path: string) =>
      path.endsWith("/temporary-grants")
        ? {
            items: [
              {
                id: 8,
                person_id: "emp",
                grant_version: 3,
                actions: { authorize_expiry: true, renew: true },
                status: "active",
                expires_at: "2026-11-01T01:00:00Z",
              },
            ],
          }
        : path.endsWith("/requests")
          ? { items: [{ id: "p6", person_id: "emp" }] }
          : {
              id: "p6",
              required_recipients: [],
              recipients: [],
              events: [],
              checklist: [
                {
                  system: "code",
                  resource_id: "repository:r",
                  destination: "transfer",
                  execution_status: "confirmed",
                  responsible_person: "hr",
                },
                {
                  system: "money",
                  resource_id: "license:o",
                  destination: "pending_disposal",
                  execution_status: "pending_disposal",
                  reason: "subscription_requires_separate_action",
                  responsible_person: "hr",
                },
              ],
            },
    );
    const wrapper = mount(PersonnelPanel, {
      props: {
        api,
        identity: { ...identity, id: "security", role: "security_admin" },
      },
    });
    await flushPromises();
    await wrapper.find(".personnel-row").trigger("click");
    await flushPromises();
    expect(wrapper.text()).toContain("收据已确认");
    expect(wrapper.text()).toContain("订阅待单独处置；未退款");
    const form = wrapper.find(".personnel-grant form");
    await form
      .find('input[type="datetime-local"]')
      .setValue("2026-11-05T09:00");
    await form.find('input[maxlength="500"]').setValue("已确认合同期限内续期");
    await form.trigger("submit");
    await flushPromises();
    const call = api.mock.calls.find(([p]) => p.endsWith("/8/renewal"));
    expect(call).toBeDefined();
    expect(JSON.parse((call as any)[1].body)).toEqual({
      expected_version: 3,
      expires_at: "2026-11-05T01:00:00.000Z",
      reason: "已确认合同期限内续期",
    });
    wrapper.unmount();
  });

  it("跨部门转岗只向当前部门主管展示独立确认入口", async () => {
    const api = vi.fn(async (path: string, init?: RequestInit) => {
      if (path.endsWith("/requests"))
        return { items: [{ id: "p6", person_id: "emp" }] };
      if (path.endsWith("/temporary-grants")) return { items: [] };
      if (path.endsWith("/p6") && init?.method !== "POST")
        return {
          id: "p6",
          mode: "role_change",
          version: 4,
          target_person_id: "emp",
          department_id: "front",
          target_department_id: "back",
          status: "waiting_handover_review",
          role_change_reviews: {},
          actions: {
            source_review: { allowed: true, scope: { department_id: "front" } },
            destination_review: { allowed: false },
          },
          required_recipients: [],
          recipients: [],
          checklist: [],
          events: [],
        };
      return { items: [] };
    });
    const wrapper = mount(PersonnelPanel, {
      props: {
        api,
        identity: {
          id: "lead",
          role: "team_lead",
          tenant: "test",
          department_id: "front",
        },
        capabilities: { managed_departments: ["front"] },
      },
    });
    await flushPromises();
    await wrapper.find(".personnel-row").trigger("click");
    await flushPromises();
    expect(wrapper.text()).toContain("确认源部门交接与撤权范围");
    expect(wrapper.text()).toContain("目标部门 back 确认：待确认");
    expect(wrapper.text()).not.toContain("确认目标岗位与新增权限范围");
    const sourceButton = wrapper
      .findAll("button")
      .find((button) => button.text().includes("确认源部门交接与撤权范围"));
    expect(sourceButton).toBeDefined();
    await sourceButton!.trigger("click");
    await flushPromises();
    expect(api).toHaveBeenCalledWith(
      "/v1/personnel/requests/p6/department-review/source",
      expect.objectContaining({ method: "POST" }),
    );
    wrapper.unmount();
  });
});
