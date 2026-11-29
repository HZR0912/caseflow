// C1：混合步骤归一化与失败提示
import { mount, flushPromises } from "@vue/test-utils";
import { afterEach, expect, it, vi } from "vitest";
import ProcurementAssistant from "../src/ProcurementAssistant.vue";

const wrappers: Array<ReturnType<typeof mount>> = [];
afterEach(() => {
  while (wrappers.length) wrappers.pop()!.unmount();
});

function formOpen(w: any) {
  return w.get("details.form-fallback").attributes("open") !== undefined;
}

function procurement(runFailed: boolean, modelAvailable?: boolean) {
  const api = vi.fn(async (path: string): Promise<any> => {
    if (path.endsWith("/procurement-options"))
      return {
        department_id: "front",
        people: [{ id: "emp", display_name: "员工", department_id: "front" }],
        catalog: [{ item_id: "ci-seat", name: "持续集成席位", vendor: "Corp" }],
        licenses: [],
        requests: [],
      };
    return {};
  });
  const w = mount(ProcurementAssistant, {
    props: {
      api,
      runFailed,
      modelAvailable,
      conversation: {
        id: "s",
        version: 1,
        submissions: [],
        turns: [{ version: 1, content: "需要持续集成工具" }],
      },
    },
  });
  wrappers.push(w);
  return w;
}

it("runFailed 为 true 时展开表单并显示新文案", async () => {
  const w = procurement(true);
  await flushPromises();
  expect(formOpen(w)).toBe(true);
  expect(w.text()).toContain("这一轮没有得到可用建议");
  expect(w.text()).toContain("可以换个说法再发一次，或者直接用下面的表单填写");
  expect(w.text()).not.toContain("发送需求并查证后，这里会给出采购建议");
});

it("runFailed 为 false 或未传时保持原行为", async () => {
  const w = procurement(false, undefined);
  await flushPromises();
  expect(formOpen(w)).toBe(false);
  expect(w.text()).toContain("发送需求并查证后，这里会给出采购建议");
  expect(w.text()).not.toContain("这一轮没有得到可用建议");
});
