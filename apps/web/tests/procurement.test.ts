// Component interaction tests use explicit API stubs. Real acceptance is p7_browser_acceptance.py.
import { flushPromises, mount } from "@vue/test-utils";
import { afterEach, expect, it, vi } from "vitest";
import ProcurementWorkspace from "../src/ProcurementWorkspace.vue";
import { ApiError } from "../src/session";
import partialFixture from "./fixtures/p8-partial-procurement.json";

const identity = { id: "emp", tenant: "test" };
const quote = {
  item_id: "ci-seat",
  quantity: 1,
  quote: "signed-quote",
  quote_id: "q1",
  total_cents: 5500,
  catalog_version: "v1",
  valid_until: "2026-11-02T00:00:00Z",
};
function apiFor(
  overrides: (path: string, init?: RequestInit) => any = () => undefined,
) {
  return vi.fn(async (path: string, init?: RequestInit) => {
    const override = overrides(path, init);
    if (override !== undefined) return await override;
    if (path.endsWith("/capabilities"))
      return {
        can_create: true,
        can_read_account: false,
        can_manage_threshold: false,
      };
    if (path.endsWith("/catalog"))
      return {
        items: [
          {
            item_id: "ci-seat",
            name: "CI",
            vendor: "Trusted Vendor",
            unit_price_cents: 5500,
            seats: 200,
          },
        ],
      };
    if (path.endsWith("/threshold"))
      return { threshold_cents: 500000, history: [] };
    if (path.endsWith("/people"))
      return {
        items: [{ id: "emp", department_id: "front" }],
        department_id: "front",
      };
    if (path.endsWith("/quote")) return quote;
    return { items: [] };
  });
}
const wrappers: ReturnType<typeof mount>[] = [];
it("真实剩余交付响应保留原订单金额和已交付席位", async () => {
  const final = partialFixture.final;
  const api = apiFor((path) => {
    if (path === "/v1/procurement/requests") return { items: [final] };
    if (path === `/v1/approval-requests/${final.id}`) return final;
  });
  const w = mount(ProcurementWorkspace, {
    props: { api, identity: { id: "hr", tenant: "fixture" } },
  });
  wrappers.push(w);
  await flushPromises();
  await w
    .findAll("button")
    .find((button) => button.text().includes(final.id))!
    .trigger("click");
  await flushPromises();
  const retained = w.get('[aria-label="保留的采购事实"]');
  expect(retained.text()).toContain("10,053.00");
  expect(retained.text()).toContain("原已交付 1 个席位保留");
  expect(retained.text()).toContain("原已购 2 席");
  // App refreshes the identity object every 15s; equal facts must preserve this detail.
  await w.setProps({ identity: { id: "hr", tenant: "fixture" } });
  await flushPromises();
  expect(w.get('[aria-label="保留的采购事实"]').text()).toContain("10,053.00");
  await w.setProps({ identity: { id: "emp", tenant: "fixture" } });
  await flushPromises();
  expect(w.find('[aria-label="保留的采购事实"]').exists()).toBe(false);
});
it("真实部分交付投影加载结束前禁用补正输入，只保留剩余原许可", async () => {
  let release: (value: unknown) => void = () => {};
  const original = partialFixture.original;
  const api = apiFor((path) => {
    if (path === `/v1/approval-requests/${original.id}`)
      return new Promise((resolve) => {
        release = resolve;
      });
    if (path.endsWith("/people"))
      return {
        department_id: "front",
        items: [
          { id: "emp", department_id: "front" },
          { id: "peer", department_id: "front" },
        ],
      };
    if (path.endsWith("/catalog"))
      return { items: original.snapshot.procurement.quotes };
  });
  const w = mount(ProcurementWorkspace, {
    props: {
      api,
      identity: { id: "hr", tenant: "fixture" },
      correction: partialFixture.correction,
    },
  });
  wrappers.push(w);
  await flushPromises();
  expect(w.get("fieldset").attributes("disabled")).toBeDefined();
  release(original);
  await flushPromises();
  expect(w.findAll("fieldset")).toHaveLength(1);
  expect(w.get("fieldset").attributes("disabled")).toBeUndefined();
  expect(
    (w.get('[aria-label="商品"]').element as HTMLSelectElement).value,
  ).toBe("sandbox-seat");
  expect(
    (w.get('input[name="lines.0.quantity"]').element as HTMLInputElement).value,
  ).toBe("2");
  await w.get('[aria-label="使用人"]').setValue(["emp", "peer"]);
  await flushPromises();
  expect(
    Array.from(
      (w.get('[aria-label="使用人"]').element as HTMLSelectElement)
        .selectedOptions,
    ).map((o) => o.value),
  ).toEqual(["emp", "peer"]);
});
afterEach(() => {
  wrappers.forEach((w) => w.unmount());
  wrappers.length = 0;
  sessionStorage.clear();
  vi.useRealTimers();
});

it("权限收紧清除账务，资源撤权停止轮询且保留原恢复键", async () => {
  vi.useFakeTimers();
  let canRead = true,
    denied = false;
  sessionStorage.setItem(
    "caseflow:p7:attempt:test:emp",
    JSON.stringify([{ key: "original-key", path: "/v1/procurement/requests" }]),
  );
  const api = apiFor((path) => {
    if (path.endsWith("/capabilities") && denied)
      return Promise.reject(new ApiError("out_of_department_scope", 403));
    if (path.endsWith("/capabilities"))
      return { can_create: true, can_read_account: canRead };
    if (path.endsWith("/requests") && denied)
      return Promise.reject(new ApiError("out_of_department_scope", 403));
    if (path.includes("/ledger"))
      return {
        items: [
          {
            id: 1,
            entry_type: "opening",
            amount_cents: 12345,
            balance_after_cents: 12345,
          },
        ],
        next_after_id: null,
      };
    if (path.endsWith("/account"))
      return { balance_cents: 12345, reconciled: true };
  });
  const w = mount(ProcurementWorkspace, { props: { api, identity, mode: 'ledger' } });
  wrappers.push(w);
  await flushPromises();
  expect(w.text()).toContain("账户与真实分页流水");
  canRead = false;
  await vi.advanceTimersByTimeAsync(3000);
  await flushPromises();
  expect(w.text()).not.toContain("账户与真实分页流水");
  expect(w.text()).not.toContain("123.45");
  denied = true;
  await vi.advanceTimersByTimeAsync(3000);
  await flushPromises();
  const reads = api.mock.calls.length;
  await vi.advanceTimersByTimeAsync(30000);
  expect(api.mock.calls.length).toBe(reads);
  expect(w.text()).toContain("out_of_department_scope");
  expect(sessionStorage.getItem("caseflow:p7:attempt:test:emp")).toContain(
    "original-key",
  );
});

it("employee sees catalog and server scope without requesting company account", async () => {
  const api = apiFor((path) => {
    if (path.endsWith("/account") || path.includes("/ledger"))
      throw new Error("forbidden");
  });
  const w = mount(ProcurementWorkspace, { props: { api, identity } });
  wrappers.push(w);
  await flushPromises();
  expect(w.text()).toContain("Trusted Vendor");
  expect(w.findAll("option").some((o) => o.text().includes("emp"))).toBe(true);
  expect(
    api.mock.calls.some(
      ([p]) => p.endsWith("/account") || p.includes("/ledger"),
    ),
  ).toBe(false);
});

it("switching identity clears finance data and ignores the previous slow account response", async () => {
  let resolveAccount!: (v: any) => void;
  let finance = true;
  const api = apiFor((path) => {
    if (path.endsWith("/capabilities"))
      return { can_create: true, can_read_account: finance };
    if (path.includes("/ledger"))
      return {
        items: [
          {
            id: 1,
            entry_type: "opening",
            amount_cents: 12345,
            balance_after_cents: 12345,
          },
        ],
        next_after_id: null,
      };
    if (path.endsWith("/account"))
      return new Promise((r) => {
        resolveAccount = r;
      });
  });
  const w = mount(ProcurementWorkspace, {
    props: { api, identity: { ...identity, id: "finance" }, mode: 'ledger' },
  });
  wrappers.push(w);
  await flushPromises();
  finance = false;
  await w.setProps({ identity, mode: 'procurement' });
  await flushPromises();
  resolveAccount({ balance_cents: 12345, reconciled: true });
  await flushPromises();
  expect(w.text()).not.toContain("账户与真实分页流水");
  expect(w.text()).not.toContain("123.45");
  expect(w.text()).toContain("Trusted Vendor");
});

it("confirms the exact quote and retries the same business attempt key after response loss", async () => {
  const submissions: RequestInit[] = [];
  const row = {
    id: "persisted",
    status: "awaiting_approval",
    requester: "emp",
    gates: [],
    snapshot: { procurement: {} },
  };
  const api = apiFor((path, init) => {
    if (path.endsWith("/requests") && init?.method === "POST") {
      submissions.push(init);
      if (submissions.length === 1)
        return Promise.reject(new Error("response_lost"));
      return row;
    }
    if (path === "/v1/approval-requests/persisted") return row;
  });
  const w = mount(ProcurementWorkspace, { props: { api, identity } });
  wrappers.push(w);
  await flushPromises();
  await w.find("textarea").setValue("开发工具");
  await w.find('select[aria-label="商品"]').setValue("ci-seat");
  await w
    .findAll("button")
    .find((b) => b.text() === "获取可信报价")!
    .trigger("click");
  await flushPromises();
  await w.find("form").trigger("submit");
  await flushPromises();
  await w.find("form").trigger("submit");
  await flushPromises();
  expect(submissions).toHaveLength(2);
  expect(submissions[0].headers).toEqual(submissions[1].headers);
  expect(JSON.parse(submissions[0].body as string)).toMatchObject({
    expected_total_cents: 5500,
    lines: [{ quote: "signed-quote", item_id: "ci-seat", quantity: 1 }],
  });
  expect(w.text()).toContain("申请 persisted");
});

it("详情附属数据未加载完时禁用补正，完成后点击必须进入原来源", async () => {
  let release: (value: unknown) => void = () => {};
  let first = true;
  const original = partialFixture.original;
  const api = apiFor((path) => {
    if (path === "/v1/procurement/requests") return { items: [original] };
    if (path === `/v1/approval-requests/${original.id}`) return original;
    if (
      path === `/v1/procurement/requests/${original.id}/manual-reviews` &&
      first
    ) {
      first = false;
      return new Promise((resolve) => {
        release = resolve;
      });
    }
  });
  const w = mount(ProcurementWorkspace, {
    props: { api, identity: { id: "hr", tenant: "fixture" } },
  });
  wrappers.push(w);
  await flushPromises();
  await w
    .findAll("button")
    .find((b) => b.text().includes(original.id))!
    .trigger("click");
  await flushPromises();
  const resume = () =>
    w.findAll("button").find((b) => b.text() === "补充并重新确认")!;
  expect(resume().attributes("disabled")).toBeDefined();
  release({ items: [] });
  await flushPromises();
  expect(resume().attributes("disabled")).toBeUndefined();
  await resume().trigger("click");
  await flushPromises();
  expect(w.text()).toContain("请重新选择商品、获取报价并确认补正版本");
  expect(
    api.mock.calls.filter(
      ([path]) => path === `/v1/approval-requests/${original.id}`,
    ),
  ).toHaveLength(2);
});
