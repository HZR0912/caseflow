<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import { manualClosureLabel } from './workflow';
import BusinessSummary from './BusinessSummary.vue';
import { token, capabilities } from './session';
const props = defineProps<{
  api: (path: string, init?: RequestInit) => Promise<any>;
  sessionId: string;
  requestRef: { kind: string; id: string };
}>();
const view = ref<any>(null), events = ref<any[]>([]), explanation = ref<any>(null);
const error = ref(''), notice = ref(''), busy = ref(false);
let cursor: string | null = null, generation = 0, alive = true, reading = false;
let timer: ReturnType<typeof setTimeout> | undefined;
let explanationKey: { version: string; key: string } | null = null;
const path = () => `/v1/assistant/conversations/${props.sessionId}/followup/${props.requestRef.kind}/${props.requestRef.id}`;
function clear() {
  generation++;
  view.value = null; events.value = []; explanation.value = null;
  cursor = null; explanationKey = null;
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
      clear(); notice.value = '事件游标已失效，正在从头重新同步当前授权记录。';
    } else {
      clear(); error.value = `跟进读取不可用：${e.message || e}。请核对当前身份或会话。`;
    }
  } finally { reading = false; }
}
async function poll() {
  await refresh();
  if (alive && !error.value) timer = setTimeout(poll, 3000);
}
async function explain() {
  if (busy.value || !view.value) return;
  busy.value = true;
  const g = generation, version = view.value.fact_version;
  if (explanationKey?.version !== version) explanationKey = { version, key: crypto.randomUUID() };
  const key = explanationKey!.key;
  try {
    const result = await props.api(path() + '/explanations', {
      method: 'POST', headers: { 'Idempotency-Key': key },
      body: JSON.stringify({ fact_version: version }),
    });
    if (valid(g) && view.value?.fact_version === version) explanation.value = result;
  } catch (e: any) {
    if (valid(g)) { explanation.value = null; error.value = `解释未取得：${e.message || e}`; await refresh(); }
  } finally { if (valid(g)) busy.value = false; }
}
async function act(action: any) {
  const g = generation;
  busy.value = true;
  try {
    const result = await props.api(path() + '/actions/' + action.id, {
      method: 'POST', body: JSON.stringify({token: action.token}),
    });
    if (valid(g)) window.location.hash = result.href;
  } catch (e: any) {
    if (valid(g)) { error.value = `操作资格已变化，请重新核对：${e.message || e}`; await refresh(); }
  } finally { if (valid(g)) busy.value = false; }
}
watch([token, () => JSON.stringify(capabilities.value)], () => { clear(); busy.value = false; });
watch(() => [props.sessionId, props.requestRef.kind, props.requestRef.id], () => { clear(); });
onMounted(poll);
onBeforeUnmount(() => { alive = false; clear(); if (timer) clearTimeout(timer); });
const manuallyClosed = computed(() => view.value?.facts.progress.state === 'manually_closed');
const actions = computed<any[]>(() => (view.value?.actions || []).filter(
  (action: any) => !manuallyClosed.value || action.id === 'open_request',
));
const labels: Record<string, string> = {
  submitted:'申请已提交', awaiting_approval:'等待审批', approved:'本关已批准',
  running:'执行中', succeeded:'执行完成', blocked:'办理受阻', cancelled:'已取消',
  expired:'已过期', waiting_effective_at:'等待生效', completed:'办理完成',
  returned_for_correction:'已按原流程退回补正', manually_closed: manualClosureLabel,
};
</script>
<template>
  <section class="followup" aria-label="提交后跟进">
    <h3>提交后跟进 · {{ requestRef.id }}</h3>
    <p v-if="error" role="alert">{{ error }}</p>
    <p v-if="notice" role="status">{{ notice }}</p>
    <template v-if="view">
      <p role="status" class="followup-status">{{ manuallyClosed ? `${manualClosureLabel}，保留实际效果` : view.facts.progress.label }}</p>
      <BusinessSummary v-if="view.facts.business.schema_version" :business="view.facts.business" />
      <p>申请版本 {{ view.facts.plan_version }} · 当前关口 {{ view.facts.current_gate || '见原流程' }}</p>
      <p>当前状态来自服务端业务投影。历史预演、审批通过、付款和交付分别核验。</p>
      <p v-for="c in view.facts.corrections" :key="c.id">原申请 {{ c.source_id }} → 后继 {{ c.result_id || '尚未提交，仍需确认及原审批' }}</p>
      <p v-if="!manuallyClosed && view.facts.remaining?.available">保留原订单、已付与已交付效果；本次只办理原流程核实的剩余范围。</p>
      <button v-if="!manuallyClosed" :disabled="busy" @click="explain">解释当前进度</button>
      <div v-if="!manuallyClosed && explanation" aria-label="跟进解释">
        <p>{{ explanation.mode === 'model' ? '模型跟进解释' : '模型解释不可用（当前事实仍可核对）' }}</p>
        <p>{{ explanation.message }}</p>
        <p v-if="explanation.decision">建议入口：{{ view.actions.find((a: any) => a.id === explanation.decision.next_action)?.label }}</p>
      </div>
      <div v-for="a in actions" :key="a.id" class="followup-action">
        <p>{{ a.label }} · 适用 {{ requestRef.id }} · {{ manuallyClosed ? '查看原办理记录' : '范围：原版本及剩余办理范围' }}</p>
        <p v-if="!manuallyClosed && a.requires_confirmation">进入原流程核对，后续业务修改仍需明确方案确认与原审批。</p>
        <button :disabled="busy" @click="act(a)">{{ a.label }}</button>
      </div>
      <details open><summary>真实办理事件（{{ events.length }}）</summary>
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
