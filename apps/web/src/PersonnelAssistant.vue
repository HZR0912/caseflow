<script setup lang="ts">
import { computed, ref } from "vue";
const props = defineProps<{
  api: (path: string, init?: RequestInit) => Promise<any>;
  conversation: any;
  modelRun: any;
  // false 表示当前环境没有可用模型；页面顶部已提示改用工作台。
  modelAvailable?: boolean;
  correctionId?: string;
  retainedCount?: number;
}>();
const emit = defineEmits<{ changed: [] }>();
const busy = ref(false),
  error = ref("");
let attempt: any = null;
const decision = computed(() => props.modelRun?.result?.decision);
const draft = computed(() => decision.value?.personnel_draft);
const context = computed(
  () =>
    props.modelRun?.result?.observations?.find(
      (o: any) => o.tool === "personnel_context",
    )?.items?.[0]?.data,
);
const labels: Record<string, string> = {
  retain: "保留",
  transfer: "交接",
  revoke: "撤销",
  grant: "独立新增",
  pending_disposal: "订阅待原财务流程单独处置",
};
function time(value: string) {
  return new Date(value).toLocaleString("zh-CN", {
    timeZone: "Asia/Shanghai",
    hour12: false,
  });
}
async function prepare() {
  if (busy.value || !draft.value) return;
  busy.value = true;
  error.value = "";
  try {
    const root = "/v1/assistant/conversations/" + props.conversation.id;
    const verified = await props.api(
      root + "/personnel-draft/" + props.modelRun.turn_key,
    );
    const signature = JSON.stringify([verified.request, props.correctionId || ""]);
    if (attempt?.signature !== signature)
      attempt = {
        signature,
        body: {
          proposal_key: crypto.randomUUID(),
          expected_version: props.conversation.version,
          request: verified.request,
          ...(props.correctionId ? { correction_id: props.correctionId } : {}),
        },
      };
    await props.api(root + "/proposals", {
      method: "POST",
      body: JSON.stringify(attempt.body),
    });
    emit("changed");
  } catch (e) {
    error.value =
      (e instanceof Error ? e.message : String(e)) +
      "。依据可能已变化，请重新查证；已提交结果使用原确认恢复。";
  } finally {
    busy.value = false;
  }
}
</script>
<template>
  <section aria-label="人员交接与授权建议" class="personnel-assistant">
    <h3 v-if="context || draft || modelAvailable !== false">
      人员交接与授权建议
    </h3>
    <p v-if="!context && modelAvailable !== false">
      说明要办理的人员、生效时间和期限后发送查证。当前身份无完整盘点权限时，仍需由有权办理人查证。
    </p>
    <template v-if="context">
      <p>
        盘点 {{ context.snapshot_id }} · HR
        {{ context.hr?.display_name || "待确认" }} / v{{
          context.hr?.version || "未知"
        }}
      </p>
      <ul>
        <li v-for="(value, system) in context.systems" :key="system">
          {{ system }}：{{
            (value as any).complete ? "范围完整" : "盘点未完成"
          }}
          · {{ (value as any).status }}
        </li>
      </ul>
      <div v-if="decision?.blockers?.length" role="alert">
        <p>
          当前依据存在阻塞，不能生成执行方案。请在原人员流程补正后重新查证。
        </p>
        <ul>
          <li v-for="reason in decision.blockers" :key="reason">
            {{ reason }}
          </li>
        </ul>
      </div>
    </template>
    <template v-if="draft">
      <p>
        {{
          draft.operation === "temporary_access"
            ? "临时授权，保留现有岗位和权限"
            : draft.operation === "role_change"
              ? "岗位差异建议"
              : "离职交接建议"
        }}
        · 人员 {{ draft.request.target_person_id }}
      </p>
      <p>
        生效 {{ time(draft.request.proposed_effective_at)
        }}<span v-if="draft.request.access_expires_at">
          · 到期 {{ time(draft.request.access_expires_at) }}</span
        >（Asia/Shanghai）
      </p>
      <p v-for="(t, i) in draft.templates" :key="i">
        {{ i ? "目标模板" : "源岗位模板" }}：{{ t?.department_id }} /
        {{ t?.job_role }} / v{{ t?.version }} · {{ t?.repo_id }} ·
        {{ t?.permission }}
      </p>
      <ul>
        <li
          v-for="change in draft.changes"
          :key="change.system + change.resource_id"
        >
          {{ labels[change.destination] }} {{ change.system }} /
          {{ change.resource_id
          }}<span v-if="change.permission"> · {{ change.permission }}</span>
        </li>
      </ul>
      <p
        v-for="r in draft.request.suggested_recipients"
        :key="r.system + r.resource_id"
      >
        建议 {{ r.person_id }} 接收 {{ r.system }} / {{ r.resource_id }}。HR
        需明确分配，接收人本人仍须确认。
      </p>
      <p>
        依据
        {{
          draft.evidence.join("、")
        }}。确认方案只发起原流程，HR、接收、部门及独立安全审批继续保留。
      </p>
      <p v-if="correctionId" class="suggest-note">
        保留已办成的 {{ retainedCount ?? 0 }} 项，本次只办剩余部分
      </p>
      <button
        class="step-cta"
        :disabled="busy || modelRun.status !== 'completed'"
        @click="prepare"
      >
        采用查证建议并生成方案
      </button>
    </template>
    <p v-if="error" role="alert">{{ error }}</p>
  </section>
</template>
<style scoped>
.personnel-assistant {
  overflow-wrap: anywhere;
}
</style>
