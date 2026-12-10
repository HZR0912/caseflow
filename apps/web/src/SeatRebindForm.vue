<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue';
import { ApiError, token } from './session';

type Intent = 'seat_rebind' | 'seat_refund';
type Ref = { kind: 'approval' | 'seat_rebind_case'; id: string };
type Selection = { request_id: string; order_id: string; seat_id: string; receiver_person_id: string; reason: string };
type FrozenSelection = Omit<Selection, 'receiver_person_id'> & { receiver_person_id: string | null; item_id: string; holder_person_id: string | null };
type Seat = { seat_id: string; holder_person_id: string | null; resource_version: string; status?: string };
type Discovery = {
  intent: Intent;
  status: 'choose_request' | 'ready' | 'blocked';
  sources: { request_id: string }[];
  request_id?: string;
  orders: { order_id: string; item_id: string; seats: Seat[] }[];
  receivers: { person_id: string; display_name: string }[];
  route: 'asset_review' | 'direct' | null;
  reason?: string;
  allocation_check_url?: string;
};
type CaseView = { case_id: string; status: string; request_ref?: Ref; selection?: FrozenSelection; can_preview?: boolean };
type Preview = { route: 'asset_review' | 'direct'; confirmation: string; confirmed_digest: string; expires_at: string; selection: FrozenSelection };
type Receipt = { request_ref: Ref; status: 'pending_asset_review' | 'submitted' | 'rejected'; case_id: string };
const unknownOutcome = 'procurement_existing_effects_require_original_reconciliation';
const blockedReasons: Record<string, string> = {
  seat_aftercare_no_readable_source: '没有可办理的原采购申请。',
  seat_aftercare_no_eligible_selection: '没有可核实的席位与合资格接收人组合。',
  seat_aftercare_evidence_unproven: '未取得足够的原单或库存证据。',
};
const props = defineProps<{
  api: (path: string, init?: RequestInit) => Promise<any>;
  sessionId?: string;
  intent?: Intent;
  caseId?: string;
  sourceRequestId?: string;
  disabled?: boolean;
}>();
const emit = defineEmits<{ settled: [receipt: Receipt] }>();
const caseMode = computed(() => Boolean(props.caseId));
const refund = computed(() => props.intent === 'seat_refund' && !caseMode.value);
const conversation = computed(() => `/v1/assistant/conversations/${encodeURIComponent(props.sessionId ?? '')}`);
const casePath = computed(() => `/v1/procurement/seat-rebinds/${encodeURIComponent(props.caseId ?? '')}`);
const discovery = ref<Discovery>();
const caseView = ref<CaseView>();
const prepared = ref<Preview>();
const receipt = ref<Receipt>();
const attempt = ref<{ key: string; body: string }>();
const requestId = ref(''), orderId = ref(''), seatId = ref(''), receiverId = ref(''), reason = ref('');
const busy = ref(false), error = ref(''), expired = ref(false), requiresRead = ref(false);
let generation = 0;
let timer: ReturnType<typeof setTimeout> | undefined;
const order = computed(() => discovery.value?.orders?.find((item) => item.order_id === orderId.value));
const seat = computed(() => order.value?.seats?.find((item) => item.seat_id === seatId.value));
const editBlockReason = computed(() => busy.value ? '正在处理，请稍候。' :
  props.disabled ? '当前页面暂不可办理，请先完成或核对当前操作。' :
  attempt.value ? '上次提交结果尚未核实，请按原确认重试，不要重新提交。' :
  receipt.value ? '本次改绑已有回执，请查看办理进度。' : '');
const canEdit = computed(() => !editBlockReason.value);
const source = computed(() => prepared.value?.selection.request_id || caseView.value?.selection?.request_id ||
  discovery.value?.request_id || props.sourceRequestId || requestId.value);
const requestHref = (id: string) => `#/workspace/requests/${encodeURIComponent(id)}`;
const hasUnknown = computed(() => discovery.value?.reason === unknownOutcome || Boolean(discovery.value?.allocation_check_url) ||
  discovery.value?.orders?.some((row) => row.seats.some((value) => value.status === 'outcome_unknown')));
const prepareBlockReason = computed(() => {
  if (refund.value) return '当前页面仅供退款盘点。';
  if (hasUnknown.value) return '存在结果未知的预留，请先到原申请核对。';
  if (requiresRead.value) return '当前盘点不能用于确认，请先重新盘点。';
  if (caseMode.value) {
    const current = caseView.value;
    if (!current) return '尚未取得受理资料，不能预览。';
    if (current.status !== 'pending_asset_review') return '当前受理状态不允许预览。';
    if (current.can_preview !== true) return '当前身份无权预览，请等待有资格的资产办理人盘点。';
    return current.selection?.receiver_person_id ? '' : '受理单未核实新接收人，请先核对原申请。';
  }
  const current = discovery.value;
  if (!current) return '尚未取得原采购申请的盘点资料。';
  if (current.status === 'choose_request') return '请先选择原采购申请。';
  if (current.status !== 'ready') return blockedReasons[current.reason ?? ''] || '当前没有可办理的改绑范围，请核对席位交付状态及办理权限。';
  if (!current.request_id) return '尚未核实原采购申请，请先核对原单。';
  if (current.route !== 'direct' && current.route !== 'asset_review') return '未核实改绑办理资格，不能预览。';
  return '';
});
const canPrepare = computed(() => !prepareBlockReason.value);
const selectedReceiver = computed(() => discovery.value?.receivers?.find((row) => row.person_id === receiverId.value));
const previewBlockReason = computed(() => {
  const blocked = editBlockReason.value || prepareBlockReason.value;
  if (blocked || caseMode.value) return blocked;
  if (!discovery.value?.orders?.length) return '当前没有可办理改绑的原购订单。';
  if (!order.value) return '请选择原购订单。';
  if (!order.value.seats?.length) return '该订单没有当前身份可办理改绑的席位。';
  if (!seat.value) return '请选择要改绑的席位。';
  if (!seat.value.resource_version) return '未核实所选席位的盘点版本，请先核对原申请。';
  if (!discovery.value?.receivers?.some((row) => row.person_id !== seat.value?.holder_person_id)) return '没有可选的新接收人；当前持有人不能作为新接收人。';
  if (!selectedReceiver.value) return '请选择新接收人。';
  if (receiverId.value === seat.value.holder_person_id) return '新接收人不能是当前持有人，请另选一人。';
  if (!reason.value.trim()) return '请填写改绑理由。';
  return '';
});
const confirmBlockReason = computed(() => {
  if (busy.value || props.disabled || receipt.value) return editBlockReason.value;
  if (prepareBlockReason.value) return prepareBlockReason.value;
  if (!prepared.value) return '请先预览改绑方案。';
  return expired.value && !attempt.value ? '预览已过期，请重新盘点。' : '';
});
const showReceipt = computed(() => receipt.value ?? (caseView.value?.status === 'submitted' && caseView.value.request_ref
  ? { request_ref: caseView.value.request_ref, status: 'submitted', case_id: caseView.value.case_id } : undefined));

function clearPreview() {
  if (timer !== undefined) clearTimeout(timer);
  timer = undefined;
  prepared.value = undefined;
  expired.value = false;
}
function post(body: unknown, key?: string): RequestInit {
  return { method: 'POST', body: JSON.stringify(body), ...(key ? { headers: { 'Idempotency-Key': key } } : {}) };
}
function message(e: unknown) { return e instanceof Error ? e.message : String(e); }
async function read(id = requestId.value) {
  if (attempt.value || (caseMode.value ? !props.caseId : !props.sessionId || !props.intent)) return;
  const g = ++generation;
  busy.value = true;
  error.value = '';
  requiresRead.value = false;
  discovery.value = undefined;
  caseView.value = undefined;
  requestId.value = id;
  orderId.value = seatId.value = receiverId.value = reason.value = '';
  clearPreview();
  try {
    if (caseMode.value) {
      const result: CaseView = await props.api(casePath.value);
      if (g !== generation) return;
      if (result.case_id !== props.caseId || (result.selection && props.sourceRequestId && result.selection.request_id !== props.sourceRequestId))
        throw new Error('受理记录与当前原申请不一致。');
      caseView.value = result;
    } else {
      const query = new URLSearchParams({ intent: props.intent! });
      if (id) query.set('request_id', id);
      const result: Discovery = await props.api(`${conversation.value}/seat-aftercare?${query}`);
      if (g !== generation) return;
      if (result.intent !== props.intent || (id && result.status === 'ready' && result.request_id !== id))
        throw new Error('盘点与当前选择不一致。');
      discovery.value = result;
    }
  } catch (e) {
    if (g === generation) error.value = `盘点不可用：${message(e)}`;
  } finally {
    if (g === generation) busy.value = false;
  }
}
watch([() => props.api, () => props.sessionId, () => props.intent, () => props.sourceRequestId, () => props.caseId, token], () => {
  generation++;
  attempt.value = undefined;
  receipt.value = undefined;
  void read('');
}, { immediate: true, flush: 'sync' });
watch([orderId, seatId, receiverId, reason], clearPreview, { flush: 'sync' });
function selectOrder(event: Event) {
  seatId.value = '';
  orderId.value = (event.target as HTMLSelectElement).value;
}
function sameSelection(frozen: FrozenSelection | undefined, expected: FrozenSelection | Selection) {
  return frozen && frozen.request_id === expected.request_id && frozen.order_id === expected.order_id &&
    frozen.seat_id === expected.seat_id && frozen.receiver_person_id === expected.receiver_person_id && frozen.reason === expected.reason;
}
async function preview() {
  if (previewBlockReason.value) return;
  const g = generation;
  const input: Selection | FrozenSelection = caseMode.value ? caseView.value!.selection! : {
    request_id: discovery.value!.request_id!, order_id: orderId.value, seat_id: seatId.value,
    receiver_person_id: receiverId.value, reason: reason.value.trim(),
  };
  const holder = caseMode.value ? caseView.value!.selection!.holder_person_id : seat.value!.holder_person_id;
  const item = caseMode.value ? caseView.value!.selection!.item_id : order.value!.item_id;
  busy.value = true;
  error.value = '';
  clearPreview();
  try {
    const result: Preview = caseMode.value ? await props.api(casePath.value, post({ preview: true })) :
      await props.api(`${conversation.value}/seat-rebind/preview`, post(input));
    if (g !== generation) return;
    const timeout = Date.parse(result.expires_at) - Date.now();
    if (!sameSelection(result.selection, input) || result.selection.holder_person_id !== holder ||
        result.selection.item_id !== item || !result.confirmation || !result.confirmed_digest ||
        (result.route !== 'direct' && (caseMode.value || result.route !== 'asset_review')) || !(timeout > 0))
      throw new Error('预览与已核实的席位或接收人不一致，请重新盘点。');
    prepared.value = result;
    timer = setTimeout(() => { expired.value = true; }, Math.min(timeout, 2_147_483_647));
  } catch (e) {
    if (g === generation) {
      requiresRead.value = true;
      error.value = `未取得可确认的盘点结果：${message(e)}`;
    }
  } finally {
    if (g === generation) busy.value = false;
  }
}
async function confirm() {
  const p = prepared.value;
  if (confirmBlockReason.value || !p) return;
  if (!attempt.value && Date.parse(p.expires_at) <= Date.now()) {
    expired.value = true;
    return;
  }
  const g = generation;
  const { request_id, order_id, seat_id, receiver_person_id, reason } = p.selection;
  const body = caseMode.value ? { confirmation: p.confirmation } :
    { request_id, order_id, seat_id, receiver_person_id, reason, confirmation: p.confirmation };
  const original = attempt.value ??= { key: crypto.randomUUID(), body: JSON.stringify(body) };
  busy.value = true;
  error.value = '';
  try {
    const result: Receipt = await props.api(caseMode.value ? casePath.value : `${conversation.value}/seat-rebind`, {
      method: 'POST', body: original.body, headers: { 'Idempotency-Key': original.key },
    });
    if (g !== generation) return;
    const kind = result?.request_ref?.kind;
    if (!result?.case_id || !result.request_ref?.id ||
        (caseMode.value && result.case_id !== props.caseId) ||
        (kind === 'seat_rebind_case' && result.request_ref.id !== result.case_id) ||
        (result.status === 'submitted' ? kind !== 'approval' && kind !== 'seat_rebind_case' :
          p.route !== 'asset_review' || kind !== 'seat_rebind_case' ||
          !['pending_asset_review', 'rejected'].includes(result.status)))
      throw new Error('本次提交回执尚未核实。');
    receipt.value = result;
    attempt.value = undefined;
    clearPreview();
    emit('settled', result);
  } catch (e) {
    if (g !== generation) return;
    if (e instanceof ApiError && e.status === 409 && e.code && [
      'confirmed_plan_changed_or_expired', unknownOutcome, 'seat_aftercare_evidence_unproven', 'seat_aftercare_case_changed',
    ].includes(e.code)) {
      attempt.value = undefined;
      clearPreview();
      requiresRead.value = true;
      error.value = e.code === unknownOutcome
        ? '存在结果未知的预留。请先到原申请核对。'
        : '席位状态已变化、证据不足或确认已过期。请重新盘点。';
    } else if (e instanceof ApiError && [401, 403, 404, 410].includes(e.status)) {
      attempt.value = undefined;
      clearPreview();
      discovery.value = caseView.value = undefined;
      requiresRead.value = true;
      error.value = '当前身份无法确认该席位，请核对原申请。';
    } else {
      error.value = `提交结果未核实，须按原确认重试：${message(e)}`;
    }
  } finally {
    if (g === generation) busy.value = false;
  }
}
onBeforeUnmount(() => { generation++; clearPreview(); });
</script>

<template>
  <section class="seat-aftercare" :aria-label="refund ? '按席退款盘点' : '采购席位改绑'" :aria-busy="busy">
    <h3>{{ refund ? '按席退款盘点' : caseMode ? '改绑受理单' : '改绑采购席位' }}</h3>
    <p v-if="error" role="alert">{{ error }}</p>
    <p v-if="busy && !discovery && !caseView" role="status">正在读取当前盘点。</p>
    <p v-if="refund && discovery?.reason && blockedReasons[discovery.reason]" role="status">{{ blockedReasons[discovery.reason] }}</p>
    <p v-if="refund && hasUnknown" role="status">存在结果未知的预留。核对原申请前不能确认改绑。</p>
    <a v-if="source && (hasUnknown || error || discovery?.status === 'blocked' || refund)" :href="requestHref(source)">到原申请核对</a>
    <template v-if="discovery?.sources?.length && !receipt">
      <label v-if="discovery.sources.length > 1 || discovery.status === 'choose_request'">
        选择原申请
        <select :value="source" :disabled="!canEdit" @change="read(($event.target as HTMLSelectElement).value)">
          <option value="" disabled>请选择</option>
          <option v-for="row in discovery.sources" :key="row.request_id" :value="row.request_id">{{ row.request_id }}</option>
        </select>
      </label>
    </template>
    <template v-if="refund">
      <ul v-if="discovery?.orders?.length" aria-label="可见席位盘点">
        <li v-for="row in discovery.orders" :key="row.order_id">
          {{ row.order_id }} · {{ row.item_id }}
          <ul><li v-for="value in row.seats" :key="value.seat_id">席位 {{ value.seat_id }} · {{ value.holder_person_id || '当前持有人未核实或不可见' }}</li></ul>
        </li>
      </ul>
      <p>按席退款暂不在此提交。请在原申请核对并联系采购或财务。</p>
    </template>
    <template v-else-if="!showReceipt">
      <p v-if="caseMode" role="status">受理编号 {{ caseId }} · {{ caseView?.status === 'pending_asset_review' ? '等待资产办理人核实' : caseView?.status === 'rejected' ? '受理已拒绝' : '状态待核对' }}</p>
      <p v-if="caseView?.status === 'pending_asset_review' && !caseView.can_preview">等待合资格资产办理人盘点，尚未生成审批申请。</p>
      <div v-if="!caseMode && discovery?.status === 'ready'" class="seat-fields">
        <label>原购订单<select :value="orderId" :disabled="!canEdit || hasUnknown" @change="selectOrder">
          <option value="">请选择</option>
          <option v-for="row in discovery.orders" :key="row.order_id" :value="row.order_id">{{ row.order_id }} · {{ row.item_id }}</option>
        </select></label>
        <label>席位<select v-model="seatId" :disabled="!canEdit || !order || hasUnknown">
          <option value="">请选择</option>
          <option v-for="value in order?.seats" :key="value.seat_id" :value="value.seat_id">{{ value.seat_id }}</option>
        </select></label>
        <label>新接收人<select v-model="receiverId" :disabled="!canEdit || !seat || hasUnknown">
          <option value="">请选择</option>
          <option v-for="row in discovery.receivers" :key="row.person_id" :value="row.person_id" :disabled="row.person_id === seat?.holder_person_id">{{ row.display_name }} · {{ row.person_id }}</option>
        </select></label>
        <label>改绑理由<textarea v-model="reason" maxlength="500" :disabled="!canEdit || hasUnknown" /></label>
      </div>
      <dl v-if="seat || caseView?.selection" class="review-values" aria-label="锁定席位信息">
        <div><dt>原申请</dt><dd>{{ source }}</dd></div>
        <div><dt>订单</dt><dd>{{ caseView?.selection?.order_id ?? order?.order_id }}</dd></div>
        <div><dt>商品</dt><dd>{{ caseView?.selection?.item_id ?? order?.item_id }}</dd></div>
        <div><dt>席位 ID</dt><dd>{{ caseView?.selection?.seat_id ?? seat?.seat_id }}</dd></div>
        <div><dt>{{ caseMode && !prepared ? '受理时核实的持有人' : '当前持有人' }}</dt><dd>{{ (caseView?.selection?.holder_person_id ?? seat?.holder_person_id) || '不可见或未核实' }}</dd></div>
        <div v-if="seat?.resource_version"><dt>盘点版本</dt><dd>{{ seat.resource_version }}</dd></div>
        <template v-if="caseView?.selection">
          <div><dt>新接收人</dt><dd>{{ caseView.selection.receiver_person_id }}</dd></div>
          <div><dt>改绑理由</dt><dd>{{ caseView.selection.reason }}</dd></div>
        </template>
      </dl>
      <p v-if="!prepared && previewBlockReason && (!busy || canPrepare)" role="status">{{ previewBlockReason }}</p>
      <button v-if="canPrepare && !prepared" type="button" :disabled="!!previewBlockReason" @click="preview">{{ caseMode ? '补盘点并预览' : '预览改绑' }}</button>
      <template v-if="prepared">
        <p role="status">{{ prepared.selection.seat_id }}：{{ prepared.selection.holder_person_id }} → {{ prepared.selection.receiver_person_id }}。{{ prepared.route === 'asset_review' ? '先进入资产受理，尚未审批。' : '提交后进入独立审批。' }}</p>
        <p v-if="confirmBlockReason || attempt" role="status">{{ confirmBlockReason || editBlockReason }}</p>
        <button type="button" :disabled="!!confirmBlockReason" @click="confirm">{{ attempt ? '按原确认重试' : prepared.route === 'asset_review' ? '确认提交资产受理' : '确认提交改绑审批' }}</button>
      </template>
    </template>
    <p v-if="showReceipt" role="status">
      <template v-if="showReceipt.status === 'submitted' && showReceipt.request_ref.kind === 'approval'">已生成改绑审批 · <a :href="requestHref(showReceipt.request_ref.id)">查看审批 {{ showReceipt.request_ref.id }}</a></template>
      <template v-else>{{ showReceipt.status === 'submitted' ? '受理已转审批' : showReceipt.status === 'rejected' ? '受理已拒绝' : '待资产受理' }} · <a v-if="source" :href="requestHref(source)">到原申请查看受理 {{ showReceipt.case_id }}</a></template>
    </p>
    <button v-if="(!showReceipt && !attempt) && (error || expired || hasUnknown || discovery?.status === 'blocked')" type="button" :disabled="!canEdit" @click="read()">重新盘点</button>
  </section>
</template>

<style scoped>
.seat-aftercare { display: grid; gap: .65rem; overflow-wrap: anywhere; }
.seat-aftercare h3, .seat-aftercare p, .seat-aftercare dl { margin: 0; }
.seat-aftercare button, .seat-aftercare select { justify-self: start; max-width: 100%; }
.seat-fields { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 12rem), 1fr)); gap: .65rem; }
label { display: grid; gap: .25rem; }
</style>
