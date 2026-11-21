<script setup lang="ts">
import { onUnmounted, ref, watch } from "vue";
import { token } from "./session";
import {
  fmt,
  labels,
  operationName,
  waitingReason,
  stageName,
  type Approval,
} from "./workflow";
const props = defineProps<{
  selected: Approval;
  api: (path: string) => Promise<any>;
}>();
const items = ref<any[]>([]);
const error = ref("");
let cursor = 0;
let generation = 0;
let accessDenied = false;
let timer: ReturnType<typeof setTimeout> | undefined;
// 正在办理的申请用短间隔增量拉取；已结束的申请不轮询，避免无意义请求。
const active = new Set([
  "awaiting_approval",
  "pending_assignment",
  "queued",
  "running",
  "retry_waiting",
  "compensating",
  "compensation_waiting",
]);
const shouldPoll = () =>
  active.has(props.selected.status) ||
  !["succeeded", "rejected", "cancelled", "expired", "blocked"].includes(
    props.selected.status,
  );
const gateName = (id: string) => (id ? stageName(props.selected, id) : "申请");
function summaryLines(summary: Record<string, any> = {}) {
  const lines: string[] = [];
  if (summary.reason) lines.push(waitingReason(summary.reason));
  if (summary.decision === "approve") lines.push("批准");
  if (summary.decision === "reject") lines.push("拒绝");
  if (summary.person_id) lines.push(`目标人员 ${summary.person_id}`);
  if (summary.rollback_request_id)
    lines.push(`独立回滚申请 ${summary.rollback_request_id}`);
  if (Array.isArray(summary.confirmed_steps) && summary.confirmed_steps.length)
    lines.push(`已确认 ${summary.confirmed_steps.length} 项回滚效果`);
  for (const key of [
    "retained",
    "compensated",
    "failed",
    "unknown",
    "not_started",
  ]) {
    if (Array.isArray(summary[key]) && summary[key].length) {
      const labels: Record<string, string> = {
        retained: "保留效果",
        compensated: "已补偿",
        failed: "失败",
        unknown: "结果未知",
        not_started: "未开始",
      };
      lines.push(`${labels[key]} ${summary[key].length} 项`);
    }
  }
  return lines;
}
const stepName = (id: string) => {
  const step =
    props.selected.snapshot?.plan?.steps?.find((s: any) => s.id === id) ||
    props.selected.execution?.steps?.find((s: any) => s.step_id === id);
  return step ? operationName(step.operation) : id;
};
watch(
  () => [props.selected, token.value] as const,
  ([next, credential], previous) => {
    clearTimeout(timer);
    // Replacing the detail object for the same request is a refresh, not a
    // second resource.  Keep the already-read cursor, but invalidate the
    // in-flight response so a late page cannot overwrite the newer state.
    if (!previous || next.id !== previous[0].id || credential !== previous[1]) {
      items.value = [];
      cursor = 0;
      accessDenied = false;
    }
    generation++;
    if (!accessDenied) void load();
  },
  { immediate: true },
);
async function load() {
  const requestId = props.selected.id;
  const current = generation;
  try {
    let more = true;
    while (more) {
      const page = await props.api(
        `/v1/approval-requests/${requestId}/events?after=${cursor}&limit=200`,
      );
      if (current !== generation) return;
      // 游标只前进不后退；id 去重防止重放页重复插入。事件按 id 排序，
      // 这样交叠页和迟到页不会改变用户看到的时间顺序。
      const byId = new Map(items.value.map((e) => [e.id, e]));
      for (const event of page.items) byId.set(event.id, event);
      items.value = [...byId.values()].sort((a: any, b: any) => a.id - b.id);
      if (page.has_more && page.next_cursor <= cursor)
        throw new Error("事件游标未前进");
      cursor = Math.max(cursor, page.next_cursor ?? cursor);
      more = page.has_more;
    }
    error.value = "";
  } catch (e) {
    if (current !== generation) return;
    // 撤权或失效时清空已显示内容，不保留可能过期的业务事件；
    // 网络类失败按退避继续尝试，避免一次抖动后时间线永久停更。
    error.value = e instanceof Error ? e.message : "业务事件读取失败";
    const status = (e as { status?: number })?.status;
    if (
      status === 401 ||
      status === 403 ||
      status === 404 ||
      error.value === "subject_inactive"
    ) {
      items.value = [];
      cursor = 0;
      accessDenied = true;
      return;
    }
  }
  if (current === generation && !error.value && shouldPoll())
    timer = setTimeout(() => void load(), 4000);
  else if (current === generation && error.value)
    timer = setTimeout(() => void load(), 15000);
}
// 不额外 watch status：轮询本身就会拉到状态推进后的事件；
// 若 status 变化时再强制加载，会和轮询并发请求并跳过游标去重。
onUnmounted(() => {
  generation++;
  clearTimeout(timer);
});
</script>
<template>
  <section aria-label="业务时间线">
    <h3>业务时间线</h3>
    <p v-if="error" role="alert">{{ error }}</p>
    <ol>
      <li v-for="event in items" :key="event.id">
        {{ fmt(event.created_at) }} · {{ gateName(event.gate_id) }}
        <span v-if="event.step_id"> · {{ stepName(event.step_id) }}</span>
        · {{ labels[event.status] || event.status }} · {{ event.actor }}
        <span v-for="line in summaryLines(event.summary)" :key="line">
          · {{ line }}</span
        >
        <span v-if="event.summary?.outcome_unknown">
          · 结果未知，等待收据核对</span
        >
      </li>
    </ol>
    <p v-if="!items.length && !error" class="muted">
      暂无业务事件。办理进度变化后会自动出现。
    </p>
  </section>
</template>
