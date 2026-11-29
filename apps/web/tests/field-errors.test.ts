import { defineComponent, ref } from "vue";
import { flushPromises, mount } from "@vue/test-utils";
import { expect, it } from "vitest";
import FieldErrors from "../src/FieldErrors.vue";

it("422 字段错误关联实际输入，可定位且清理后不留无效标记", async () => {
  const issues = ref([
    { loc: ["body", "lines", 0, "quantity"], msg: "数量必须大于零" },
  ]);
  const wrapper = mount(
    defineComponent({
      components: { FieldErrors },
      setup: () => ({ issues }),
      template:
        '<main><FieldErrors :issues="issues" /><input name="lines.0.quantity" /></main>',
    }),
    { attachTo: document.body },
  );
  await flushPromises();
  const input = wrapper.get("input");
  expect(input.attributes("aria-invalid")).toBe("true");
  expect(input.attributes("aria-describedby")).toBe(
    wrapper.findAll("p")[1].attributes("id"),
  );
  expect(document.activeElement).toBe(input.element);
  await wrapper.get("button").trigger("click");
  expect(document.activeElement).toBe(input.element);
  issues.value = [];
  await flushPromises();
  expect(input.attributes("aria-invalid")).toBeUndefined();
  wrapper.unmount();
});

it("重复字段错误保留原辅助说明，卸载后不重建错误标记", async () => {
  const issues = ref([
    { loc: ["body", "quantity"], msg: "错误一" },
    { loc: ["body", "quantity"], msg: "错误二" },
  ]);
  const wrapper = mount(
    defineComponent({
      components: { FieldErrors },
      setup: () => ({ issues }),
      template:
        '<main><FieldErrors :issues="issues" /><input name="quantity" aria-describedby="quantity-help" /></main>',
    }),
    { attachTo: document.body },
  );
  await flushPromises();
  const input = wrapper.get("input").element;
  expect(input.getAttribute("aria-describedby")!.split(" ")).toHaveLength(3);
  issues.value = [];
  await flushPromises();
  expect(input.getAttribute("aria-describedby")).toBe("quantity-help");
  issues.value = [{ loc: ["body", "quantity"], msg: "late" }];
  wrapper.unmount();
  await flushPromises();
  expect(input.getAttribute("aria-invalid")).toBeNull();
  expect(input.getAttribute("aria-describedby")).toBe("quantity-help");
});
