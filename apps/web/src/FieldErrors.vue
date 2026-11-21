<script setup lang="ts">
import { nextTick, onUnmounted, ref, watch } from "vue";
const props = defineProps<{
  issues: { loc: (string | number)[]; msg: string }[];
}>();
const root = ref<HTMLElement>();
const prefix = "validation-" + crypto.randomUUID();
let marked: {
  element: HTMLElement;
  invalid: string | null;
  described: string | null;
}[] = [];
let generation = 0;
function clear() {
  for (const { element, invalid, described } of marked) {
    if (invalid === null) element.removeAttribute("aria-invalid");
    else element.setAttribute("aria-invalid", invalid);
    if (described === null) element.removeAttribute("aria-describedby");
    else element.setAttribute("aria-describedby", described);
  }
  marked = [];
}
function field(index: number) {
  const path = props.issues[index]?.loc.filter((v) => v !== "body").join(".");
  return Array.from(
    root.value?.parentElement?.querySelectorAll<HTMLElement>("[name]") || [],
  ).find((element) => element.getAttribute("name") === path);
}
watch(
  () => props.issues,
  async () => {
    const current = ++generation;
    clear();
    await nextTick();
    if (current !== generation) return;
    props.issues.forEach((_, index) => {
      const input = field(index);
      if (input) {
        const invalid = input.getAttribute("aria-invalid");
        const described = input.getAttribute("aria-describedby");
        if (!marked.some((m) => m.element === input))
          marked.push({ element: input, invalid, described });
        input.setAttribute("aria-invalid", "true");
        input.setAttribute(
          "aria-describedby",
          [described, `${prefix}-${index}`].filter(Boolean).join(" "),
        );
      }
    });
    marked[0]?.element.focus();
  },
  { immediate: true },
);
onUnmounted(() => {
  generation++;
  clear();
});
</script>
<template>
  <div ref="root" role="alert" v-if="issues.length" class="message error">
    <p>请修正以下字段后重新核对：</p>
    <p v-for="(issue, index) in issues" :key="index" :id="`${prefix}-${index}`">
      <button type="button" class="text-button" @click="field(index)?.focus()">
        {{ issue.loc.filter((v) => v !== "body").join(".") || "申请内容" }}：{{
          issue.msg
        }}
      </button>
    </p>
  </div>
</template>
