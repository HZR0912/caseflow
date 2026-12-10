<script setup lang="ts">
import { onUnmounted, ref, watch } from "vue";
import { token } from "./session";
const props = defineProps<{
  record: any;
  kind: "approval" | "personnel";
  canReturn: boolean;
  requester: boolean;
  disabled?: boolean;
  api: (path: string, init?: RequestInit) => Promise<any>;
}>();
const emit = defineEmits<{
  refresh: [];
  resume: [record: any];
  open: [id: string];
}>();
const reason = ref("");
const fields = ref("");
const busy = ref(false);
const error = ref("");
const fieldLabel = (field: string) =>
  ({
    text: "业务事由",
    purpose: "采购用途",
    proposed_effective_at: "拟生效时间",
    target_person_id: "办理人员",
    target_person_ids: "办理人员",
    target_department_id: "目标部门",
    target_job_role: "目标岗位",
    department_id: "费用归属部门",
    lines: "商品、数量与使用人",
    assignee_ids: "使用人",
    procurement: "附带采购需求",
    expected_total_cents: "确认应付总额",
    quote: "报价版本",
    departure_type: "离职类型",
    effective_at: "生效时间",
    reason: "办理原因",
  })[field] || "需核对的业务字段";
let attempt: { body: string; key: string } | null = null;
let generation = 0;
watch(
  () => [props.kind, props.record.id, props.canReturn, token.value],
  () => {
    generation++;
    reason.value = "";
    fields.value = "";
    error.value = "";
    busy.value = false;
    attempt = null;
  },
);
onUnmounted(() => {
  generation++;
});
async function send() {
  if (busy.value || props.disabled || !props.canReturn) return;
  const version = generation;
  busy.value = true;
  error.value = "";
  try {
    const values = {
      reason: reason.value.trim(),
      fields: fields.value
        .split(/[,，\n]/)
        .map((v) => v.trim())
        .filter(Boolean),
      source_version: String(
        props.kind === "approval"
          ? props.record.plan_hash
          : props.record.version,
      ),
      gate_id: props.record.current_gate || null,
    };
    const body = JSON.stringify([props.kind, props.record.id, values]);
    if (!attempt || attempt.body !== body)
      attempt = { body, key: crypto.randomUUID() };
    await props.api(
      `/v1/${props.kind === "approval" ? "approval-requests" : "personnel/requests"}/${props.record.id}/return-for-correction`,
      {
        method: "POST",
        body: JSON.stringify({ ...values, operation_key: attempt.key }),
      },
    );
    if (version === generation) emit("refresh");
  } catch (e) {
    if (version === generation)
      error.value = e instanceof Error ? e.message : "退回未完成";
  } finally {
    if (version === generation) busy.value = false;
  }
}
</script>
<template>
  <section aria-label="退回补正" class="correction-panel">
    <p v-if="error" role="alert">{{ error }}</p>
    <div v-for="entry in record.corrections || []" :key="entry.id">
      <h4>退回补正记录</h4>
      <p>
        {{ entry.reason }} · 需补充：{{
          entry.fields.map(fieldLabel).join("、")
        }}
      </p>
      <p>原版本 {{ entry.source_version }} · 退回人 {{ entry.actor }}</p>
      <a
        v-if="entry.result_id && kind === 'approval'"
        :href="'#request/' + entry.result_id"
        >补正版本 {{ entry.result_id }}</a
      >
      <button
        v-else-if="entry.result_id"
        :disabled="busy || disabled"
        @click="emit('open', entry.result_id)"
      >
        查看补正版本 {{ entry.result_id }}
      </button>
      <button
        v-else-if="requester"
        :disabled="busy || disabled"
        @click="emit('resume', entry)"
      >
        补充并重新确认
      </button>
      <p>旧未执行授权已停止；新版本需要重新确认和审批，已发生效果保留。</p>
    </div>
    <details
      v-if="
        canReturn &&
        !record.corrections?.some((r: any) => r.source_id === record.id)
      "
    >
      <summary>退回补充资料</summary>
      <form @submit.prevent="send">
        <label
          >退回原因<textarea v-model="reason" required maxlength="1000" :disabled="busy || disabled" />
        </label>
        <label
          >需补充字段（逗号分隔）<input
            v-model="fields"
            required
            maxlength="1000"
            :disabled="busy || disabled"
        /></label>
        <button :disabled="busy || disabled || !reason.trim() || !fields.trim()">
          记录退回并停止旧授权
        </button>
      </form>
    </details>
  </section>
</template>
<style scoped>
.correction-panel {
  overflow-wrap: anywhere;
}
label {
  display: block;
  margin: 12px 0;
}
input,
textarea {
  display: block;
  width: 100%;
  box-sizing: border-box;
}
</style>
