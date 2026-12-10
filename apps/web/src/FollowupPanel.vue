<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import { manualClosureLabel } from './workflow';
import BusinessSummary from './BusinessSummary.vue';
import { token, capabilities } from './session';
import { thinkingModeFields, type ThinkingMode } from './thinking-mode';
const props = defineProps<{
  api: (path: string, init?: RequestInit) => Promise<any>;
  sessionId: string;
  requestRef: { kind: string; id: string };
  thinkingMode?: ThinkingMode;
}>();
const view = ref<any>(null), events = ref<any[]>([]), explanation = ref<any>(null);
const error = ref(''), notice = ref(''), busy = ref(false);
let cursor: string | null = null, generation = 0, alive = true, reading = false;
let timer: ReturnType<typeof setTimeout> | undefined;
let explanationKey: { version: string; key: string; mode: ThinkingMode; complete: boolean } | null = null;
const path = () => `/v1/assistant/conversations/${props.sessionId}/followup/${props.requestRef.kind}/${props.requestRef.id}`;
// Reset displayed data without discarding a request key for the same scope.
function clearView() {
  generation++;
  busy.value = false;
  reading = false;
  if (timer !== undefined) clearTimeout(timer);
  timer = undefined;
  view.value = null; events.value = []; explanation.value = null;
  cursor = null;
}
function valid(g: number) { return alive && g === generation; }
async function refresh() {
  if (reading || !alive) return;
  reading = true;
  const g = generation;
  try {
    let more = true;
    // Each page has a bounded limit; a later poll continues a large backlog.
    for (let pages = 0; more && pages < 10; pages++) {
      const result = await props.api(path() + (cursor ? '?cursor=' + encodeURIComponent(cursor) : ''));
      if (!valid(g)) return;
      const seen = new Map(events.value.map(e => [e.id, e]));
      for (const event of result.events) seen.set(event.id, event);
      events.value = [...seen.values()].sort((a, b) => a.sequence - b.sequence);
      if (view.value?.fact_version !== result.fact_version) explanation.value = null;
      view.value = result; cursor = result.cursor; more = result.has_more;
      error.value = '';
    }
  } catch (e: any) {
    if (!valid(g)) return;
    if (e.code === 'assistant_followup_resync_required' || String(e.message).includes('assistant_followup_resync_required')) {
      clearView(); error.value = ''; notice.value = '事件游标已失效，正在从头重新同步当前授权记录。';
      schedule();
    } else {
      clearView(); notice.value = ''; error.value = `跟进读取不可用：${e.message || e}。请核对当前身份或会话。`;
    }
  } finally {
    if (valid(g)) {
      reading = false;
      if (!error.value) schedule();
    }
  }
}
function schedule() {
  if (!alive || timer !== undefined) return;
  timer = setTimeout(() => { timer = undefined; void refresh(); }, 3000);
}
async function explain() {
  if (busy.value || !view.value) return;
  busy.value = true;
  const g = generation, version: string = view.value.fact_version;
  const mode = props.thinkingMode ?? 'fast';
  if (!explanationKey || explanationKey.version !== version || (explanationKey.complete && explanationKey.mode !== mode)) {
    explanationKey = { version, key: crypto.randomUUID(), mode, complete: false };
  }
  const attempt = explanationKey;
  try {
    const result = await props.api(path() + '/explanations', {
      method: 'POST', headers: { 'Idempotency-Key': attempt.key },
      body: JSON.stringify({ fact_version: version, ...thinkingModeFields(attempt.mode) }),
    });
    attempt.complete = result.reason !== 'explanation_in_progress_or_interrupted';
    if (valid(g) && view.value?.fact_version === version) explanation.value = result;
  } catch (e: any) {
    if (valid(g) && view.value?.fact_version === version) {
      explanation.value = null; error.value = `解释未取得：${e.message || e}`; await refresh();
    }
  } finally { if (valid(g)) busy.value = false; }
}
async function act(action: NavigationAction) {
  if (busy.value || !view.value || !actions.value.includes(action)) return;
  const g = generation, version = view.value.fact_version;
  const original = `#/workspace/${props.requestRef.kind === 'approval' ? 'requests' : 'personnel'}/${props.requestRef.id}`;
  busy.value = true;
  try {
    const result = await props.api(path() + '/actions/' + action.id, {
      method: 'POST', body: JSON.stringify({token: action.token}),
    });
    if (!valid(g) || view.value?.fact_version !== version) return;
    if (result.original_flow_required !== true || result.fact_version !== version || result.href !== original) {
      error.value = '未取得当前申请的原流程入口，请刷新后核对。';
      return;
    }
    window.location.hash = original;
  } catch (e: any) {
    if (valid(g) && view.value?.fact_version === version) {
      error.value = `原流程入口已变化，请重新核对：${e.message || e}`;
      await refresh();
    }
  } finally { if (valid(g)) busy.value = false; }
}
function changeScope() {
  explanationKey = null;
  clearView(); error.value = ''; notice.value = '';
  schedule();
}
watch([token, () => JSON.stringify(capabilities.value), () => props.api], changeScope, { flush: 'sync' });
watch(() => [props.sessionId, props.requestRef.kind, props.requestRef.id], changeScope, { flush: 'sync' });
onMounted(refresh);
onBeforeUnmount(() => { alive = false; explanationKey = null; clearView(); });
const manuallyClosed = computed(() => view.value?.facts.progress.state === 'manually_closed');
const business = computed(() => view.value?.facts.business);
const gateNames: Record<string, string> = {
  procurement: '部门主管', finance: '独立财务', foundation: '基础资源确认',
  access: '访问权限审批', new_access: '目标部门权限审批', security: '安全审批',
  identity: '账号审批', hr: '人事确认', hr_confirmation: '人事确认',
};
function isApprovalWaiting(status: unknown) {
  return status === 'awaiting_approval' || status === 'pending_assignment';
}
const approvalQueue = computed(() => {
  const facts = view.value?.facts;
  const status = business.value?.status;
  const state = facts?.progress?.state;
  const progress = business.value?.progress;
  if (!isApprovalWaiting(status) || (props.requestRef.kind === 'approval' && facts.status && !isApprovalWaiting(facts.status)) ||
      (state && state !== 'waiting_others' && !isApprovalWaiting(state))) return;
  const pending = status === 'pending_assignment' || facts.status === 'pending_assignment' || state === 'pending_assignment';
  const ids: unknown = progress?.candidate_ids;
  const candidates = !pending && progress?.assignment_status === 'candidates_only' && Array.isArray(ids)
    ? [...new Set(ids.filter((id): id is string => typeof id === 'string' && Boolean(id.trim())))] : [];
  const gate = progress?.current_gate;
  const gateName = Object.hasOwn(gateNames, gate) ? gateNames[gate] : '未取得关口名称';
  return {
    pending, candidates, gateName,
    next: pending ? '等待配置合格审批人' : progress?.next_action || '等待合格审批人',
    waitingNote: pending && progress?.waiting_reason ? '当前关口尚未配置合格审批人。' : '',
  };
});
const navigationIds = ['open_request', 'reconcile', 'review_remaining'] as const;
type NavigationId = typeof navigationIds[number];
type NavigationAction = { id: NavigationId; label: string; token: string };
const navigationLabels: Record<NavigationId, string> = {
  open_request: '进入原办理流程核对',
  reconcile: '进入原键核对',
  review_remaining: '核对保留效果与原补正流程',
};
const actions = computed<NavigationAction[]>(() => navigationIds.flatMap(id => {
  if (manuallyClosed.value && id !== 'open_request') return [];
  if (!view.value?.facts.allowed_actions?.some((action: { id: string }) => action.id === id)) return [];
  const token = view.value.actions?.find((action: { id: string }) => action.id === id)?.token;
  return typeof token === 'string' && token ? [{ id, label: navigationLabels[id], token }] : [];
}));
const suggestedAction = computed(() => actions.value.find(action => action.id === explanation.value?.decision?.next_action));
const labels: Record<string, string> = {
  submitted:'申请已提交', awaiting_approval:'等待审批', approved:'本关已批准',
  running:'执行中', succeeded:'执行完成', blocked:'办理受阻', cancelled:'已取消',
  expired:'已过期', waiting_effective_at:'等待生效', completed:'办理完成',
  returned_for_correction:'已按原流程退回补正', manually_closed: manualClosureLabel,
};
</script>
<template>
  <section class="followup" aria-label="提交后跟进">
    <h3>提交后跟进 · 申请单号 {{ requestRef.id }}</h3>
    <p v-if="error" role="alert">{{ error }}</p>
    <p v-if="notice" role="status">{{ notice }}</p>
    <template v-if="view">
      <p role="status" class="followup-status">{{ manuallyClosed ? `${manualClosureLabel}，保留实际效果` : view.facts.progress.label }}</p>
      <section v-if="approvalQueue" aria-label="当前审批去向">
        <p><strong>当前关口：{{ approvalQueue.gateName }}</strong></p>
        <p v-if="approvalQueue.pending">待指派：尚无已指派的审批人。</p>
        <p v-else-if="approvalQueue.candidates.length">有资格处理的候选账号：{{ approvalQueue.candidates.join('、') }}（候选不等于已指派）。</p>
        <p v-else>未取得可见的候选审批人资料，不能确认由谁处理。</p>
        <p>下一步：{{ approvalQueue.next }}。{{ approvalQueue.waitingNote }}</p>
        <p v-if="approvalQueue.pending">指派后由有资格的审批人在工作台待办审批；使用人等待交付，无须代审。</p>
        <p v-else>有资格的审批人在工作台待办审批；使用人等待交付，无须代审。</p>
      </section>
      <p v-if="business?.business_type === 'procurement'">可在本对话直接说“换绑”或“退席”发起售后。能否办理以原单、交付状态和当前权限的核验结果为准。</p>
      <BusinessSummary v-if="business?.schema_version" :business="business" />
      <p>申请版本 {{ view.facts.plan_version }}</p>
      <p>当前状态来自服务端业务投影。历史预演、审批通过、付款和交付分别核验。</p>
      <p v-for="c in view.facts.corrections" :key="c.id">原申请 {{ c.source_id }} → 后继 {{ c.result_id || '尚未提交，仍需确认及原审批' }}</p>
      <p v-if="!manuallyClosed && view.facts.remaining?.available">核对原订单、已付与已交付效果；剩余范围和办理资格以原流程为准。</p>
      <button v-if="!manuallyClosed" :disabled="busy" @click="explain">解释当前进度</button>
      <div v-if="!manuallyClosed && explanation" aria-label="跟进解释">
        <p>{{ explanation.mode === 'model' ? '模型跟进解释' : '模型解释不可用（当前事实仍可核对）' }}</p>
        <p>{{ explanation.message }}</p>
        <p v-if="suggestedAction">建议核对入口：{{ suggestedAction.label }}</p>
      </div>
      <p v-if="actions.length">独立审批在工作台待办办理；以下入口仅用于查看原申请详情或按原键核对，不会发起售后。原单记录与后续补正范围以原详情或工作台核验为准。</p>
      <div v-for="a in actions" :key="a.id" class="followup-action">
        <button type="button" :disabled="busy" @click="act(a)">{{ a.label }}</button>
      </div>
      <details><summary>真实办理事件（{{ events.length }}）</summary>
        <ol><li v-for="e in events" :key="e.id" :data-event-id="e.id">{{ e.sequence }} · {{ labels[e.status] || '原流程记录已更新' }} · {{ new Date(e.occurred_at).toLocaleString('zh-CN', {timeZone:'Asia/Shanghai'}) }}</li></ol>
      </details>
    </template>
    <p v-else-if="!error">正在读取当前授权业务事实。</p>
    <button :disabled="busy" @click="refresh">刷新办理进度</button>
  </section>
</template>
<style scoped>
.followup { border-top: 1px solid var(--line, #dde4eb); padding-block: 16px; overflow-wrap: anywhere; }
.followup-status { font-weight: 600; }
.followup-action { margin-block: 16px; }
</style>
