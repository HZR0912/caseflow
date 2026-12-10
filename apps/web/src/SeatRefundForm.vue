<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue';
import { money } from './money';
import { ApiError, token } from './session';

type Seat = { seat_id: string; status: 'active' | 'inactive' | 'refunded'; holder_person_id?: string; selectable: boolean };
type Order = { order_id: string; item_id: string; seats: Seat[]; unassigned_count: number | null; refunded_count: number | null; reference_unit_cap_cents: number | null; blocked_reason?: string };
type Stop = { seat_id: string; status: string; request_id?: string; can_handle_stop?: boolean; handle_url?: string };
type RefundCase = { case_id: string; request_id?: string; order_id: string; status: string; refund_status?: string | null; seat_units: number; refund_request_id?: string; stops?: Stop[] };
type Review = { review_id: string; case_id: string; status: string; version: number; cap_cents?: number; approved_cents?: number; execution_request_id?: string; refund_status?: string; can_resolve?: boolean };
type Discovery = { status: 'ready' | 'choose_request' | 'blocked'; sources: { request_id: string }[]; request_id?: string; orders: Order[]; cases?: RefundCase[]; reason?: string; outcome_unknown?: boolean; allocation_check_url?: string };
type Selection = { request_id: string; order_id: string; seat_ids: string[]; unassigned_count: number; reason: string };
type Preview = { route: 'b1' | 'b2'; cap_cents: number | null; confirmed_digest: string; expires_at: string };
type Decision = { expected_version: number; decision: 'approve' | 'reject'; amount_cents?: number; reason: string };
type Attempt = { key: string; body: string; path: string };
const props = defineProps<{
  api: (path: string, init?: RequestInit) => Promise<any>;
  sessionId?: string;
  requestId?: string;
  identityKey?: string;
  disabled?: boolean;
  sidepane?: boolean;
  draftTarget?: HTMLElement | null;
}>();
const emit = defineEmits<{ 'preview-ready': []; 'open-detail': []; 'finance-action-completed': [] }>();
const finance = computed(() => !!props.requestId && !props.sessionId);
const modalMode = computed(() => !finance.value && !!props.sidepane);
const modalOpen = ref(modalMode.value);
const base = computed(() => `/v1/assistant/conversations/${encodeURIComponent(props.sessionId ?? '')}`);
const reviewsPath = computed(() => `/v1/procurement/requests/${encodeURIComponent(props.requestId ?? '')}/seat-refunds`);
const view = ref<Discovery>(), reviews = ref<Review[]>([]), cases = ref<RefundCase[]>([]);
const receipt = ref<RefundCase>();
const source = ref(''), orderId = ref(''), seatIds = ref<string[]>([]), units = ref<number | string>(0), reason = ref('');
const selectedReview = ref(''), decision = ref<Decision['decision']>('approve'), amount = ref<number | string>(''), decisionReason = ref('');
const frozen = ref<{ preview: Preview; selection: Selection }>(), attempt = ref<Attempt>();
const stopCheck = ref<{ path: string; seat_id: string; holder_person_id: string; resource_version: string }>();
const busy = ref(false), error = ref(''), notice = ref(''), expired = ref(false), reconcile = ref(false);
watch(modalMode, (enabled) => { if (enabled) modalOpen.value = true; });
let epoch = 0;
let expiryTimer: ReturnType<typeof setTimeout> | undefined;
const retryBlockReason = computed(() => busy.value ? '正在处理，请稍候。' :
  props.disabled ? '当前页面暂不可办理，请先完成或核对当前操作。' : '');
const attemptNote = '上次提交结果尚未核实，请按原确认重试，不要重新提交。';
const lockReason = computed(() => retryBlockReason.value || (attempt.value ? attemptNote : ''));
const locked = computed(() => !!lockReason.value);
const order = computed(() => view.value?.orders.find((o) => o.order_id === orderId.value));
const original = computed(() => props.requestId || view.value?.request_id || source.value);
const unknownCode = 'procurement_existing_effects_require_original_reconciliation';
const isUnknown = (code?: string) => code === unknownCode || code === 'procurement_allocation_batch_in_progress' || Boolean(code?.includes('unknown'));
const unknown = computed(() => reconcile.value || view.value?.outcome_unknown === true || !!view.value?.allocation_check_url || isUnknown(view.value?.reason) || isUnknown(order.value?.blocked_reason));
const whole = (n: unknown): n is number => typeof n === 'number' && Number.isSafeInteger(n) && n >= 0;
const allowedSeats = computed(() => new Set(order.value?.seats.filter((s) => s.selectable && (s.status === 'active' || s.status === 'inactive')).map((s) => s.seat_id)));
const seatCountLimit = computed(() => whole(order.value?.unassigned_count) ? order.value.unassigned_count : 0);
const selectionBlockReason = computed(() => {
  const current = view.value;
  const selected = order.value;
  const count = units.value;
  if (unknown.value) return '存在结果未知的原单操作，请先到原申请核对。';
  if (!current) return '尚未取得原采购申请的退席资料。';
  if (current.status === 'choose_request') return '请先选择原采购申请。';
  if (current.status !== 'ready') return '当前没有可办理的退席范围，请核对原单实付、席位状态和办理权限。';
  if (!current.request_id) return '尚未核实原采购申请，请先核对原单。';
  if (!current.orders.length) return '该申请没有可办理退席的实付订单。';
  if (!selected) return '请选择实付订单。';
  if (selected.blocked_reason) return '该订单当前不能按席办理，请核对原申请中的订单状态和办理权限。';
  if (!allowedSeats.value.size && !seatCountLimit.value) return '该订单没有可退的具体席位，也没有已核实可退的未分配额度。';
  if (!whole(count)) return '未分配数量须为非负整数。';
  if (count > 10_000 || count > seatCountLimit.value) return `未分配数量不能超过 ${Math.min(10_000, seatCountLimit.value)} 席。`;
  const ids = seatIds.value;
  if (ids.length > 200) return '单次最多选择 200 个具体席位。';
  if (new Set(ids).size !== ids.length || !ids.every((id) => allowedSeats.value.has(id))) return '所选席位重复或已不可退，请重新选择。';
  if (!ids.length && !count) {
    if (!seatCountLimit.value) return '请勾选要退的具体席位。';
    if (!allowedSeats.value.size) return '请填写要退的未分配数量。';
    return '请勾选要退的具体席位，或填写要退的未分配数量。';
  }
  if (!reason.value.trim()) return '请填写退席理由。';
  if (reason.value.trim().length > 500) return '退席理由不能超过 500 字。';
  return '';
});
const selection = computed<Selection | undefined>(() => {
  if (selectionBlockReason.value) return;
  return { request_id: view.value!.request_id!, order_id: order.value!.order_id, seat_ids: [...seatIds.value].sort(),
    unassigned_count: units.value as number, reason: reason.value.trim() };
});
const previewBlockReason = computed(() => lockReason.value || selectionBlockReason.value);
const confirmBlockReason = computed(() => {
  if (lockReason.value) return lockReason.value;
  if (unknown.value) return selectionBlockReason.value;
  const current = frozen.value;
  if (!current) return '请先核对并冻结退席方案。';
  if (expired.value) return '预览已过期，请重新核对。';
  if (JSON.stringify(current.selection) !== JSON.stringify(selection.value)) return '退席选择已变化，请重新核对方案。';
  return '';
});
const approvalLink = (id: string) => `#/workspace/requests/${encodeURIComponent(id)}`;
const progress = computed(() => {
  const rows = cases.value;
  return receipt.value?.request_id === original.value && receipt.value && !rows.some((row) => row.case_id === receipt.value?.case_id)
    ? [...rows, receipt.value] : rows;
});
const stateLabels: Record<string, string> = {
  pending_stop: '待停用', pending_asset_review: '待资产办理人核对', stopped: '停用收据已核实', pending: '待审批',
  manual_review_required: '待财务核定', rejected: '已拒绝',
  awaiting_approval: '待审批或回账', outcome_unknown: '供应方结果未知，须按原操作核对',
  refunded: '退款收据待核实', cancelled: '已取消', blocked: '办理受阻',
};
const refundLabels: Record<string, string> = {
  pending: '退款待审批', awaiting_approval: '退款待审批', approved_ready: '退款待执行',
  queued: '退款待执行', running: '退款执行中', retry_waiting: '退款等待重试',
  rejected: '退款审批未通过', failed: '退款执行失败', retry_exhausted: '退款重试已停止，待人工处理',
  cancelled: '退款执行已取消', expired: '退款审批已过期', blocked: '退款执行受阻',
  succeeded: '退款执行已完成，回账待核实', refunded: '退款收据已确认，已回账',
};
const reviewLabels: Record<string, string> = {
  manual_review_required: '待财务核定', approved: '财务已批准', rejected: '财务已拒绝',
};
const outcomeUnknown = (row: RefundCase) => row.status === 'outcome_unknown' || row.refund_status === 'outcome_unknown' ||
  row.stops?.some((stop) => stop.status === 'outcome_unknown');
function label(status: string) { return stateLabels[status] || '状态待核对'; }
function progressLabel(row: RefundCase) {
  if (outcomeUnknown(row)) return label('outcome_unknown');
  if (row.refund_status) return refundLabels[row.refund_status] || '退款执行状态待核对';
  return label(row.status);
}
function clearPreview() {
  if (expiryTimer !== undefined) clearTimeout(expiryTimer);
  expiryTimer = undefined;
  expired.value = false;
  frozen.value = undefined;
}
function resetSelection() { orderId.value = ''; seatIds.value = []; units.value = 0; reason.value = ''; clearPreview(); }
function clearDecision() { selectedReview.value = ''; decision.value = 'approve'; amount.value = ''; decisionReason.value = ''; }
function write(body: string, key?: string): RequestInit {
  return { method: 'POST', body, ...(key ? { headers: { 'Idempotency-Key': key } } : {}) };
}
function alertText(e: unknown) { return e instanceof Error ? e.message : '服务暂不可用'; }
async function readEmployee(id: string) {
  const params = new URLSearchParams({ intent: 'seat_refund' });
  if (id) params.set('request_id', id);
  return await props.api(`${base.value}/seat-aftercare?${params}`) as Discovery;
}
function financeRows(data: { reviews?: Review[]; cases?: RefundCase[] }) {
  reviews.value = Array.isArray(data.reviews) ? data.reviews : [];
  cases.value = Array.isArray(data.cases) ? data.cases : [];
}
async function refresh(id = source.value, preserveError = false) {
  if (attempt.value || (!props.sessionId && !props.requestId)) return;
  const g = ++epoch;
  const previousOrder = orderId.value;
  busy.value = true;
  if (!preserveError) error.value = '';
  reconcile.value = false;
  view.value = undefined;
  cases.value = [];
  reviews.value = [];
  stopCheck.value = undefined;
  clearDecision();
  resetSelection();
  source.value = id;
  try {
    if (finance.value) {
      const data = await props.api(reviewsPath.value);
      if (g === epoch) financeRows(data);
    } else {
      const data = await readEmployee(id);
      if (g !== epoch) return;
      if (!Array.isArray(data.orders) || (id && data.request_id && data.request_id !== id)) throw new Error('原申请盘点与当前选择不一致。');
      view.value = data;
      cases.value = Array.isArray(data.cases) ? data.cases : [];
      orderId.value = data.orders.some((o) => o.order_id === previousOrder) ? previousOrder : data.orders.length === 1 ? data.orders[0].order_id : '';
    }
  } catch (e) {
    if (g === epoch) error.value = `无法读取当前退款资料：${alertText(e)}`;
    return false;
  } finally { if (g === epoch) busy.value = false; }
  return g === epoch;
}
async function refreshAfterFinanceAction() {
  const projectedEpoch = epoch + 1;
  if (await refresh() && projectedEpoch === epoch) emit('finance-action-completed');
}
watch([() => props.api, () => props.sessionId, () => props.requestId, () => props.identityKey, token], () => {
  epoch++;
  attempt.value = undefined;
  receipt.value = undefined;
  notice.value = '';
  void refresh('');
}, { immediate: true, flush: 'sync' });
watch([seatIds, units, reason], clearPreview, { flush: 'sync' });
watch(orderId, () => { seatIds.value = []; units.value = 0; clearPreview(); }, { flush: 'sync' });
async function preview() {
  const input = selection.value;
  if (!input || previewBlockReason.value) return;
  const g = epoch;
  const body = JSON.stringify(input);
  busy.value = true;
  error.value = '';
  clearPreview();
  try {
    const p: Preview = await props.api(`${base.value}/seat-refunds/preview`, write(body));
    if (g !== epoch || body !== JSON.stringify(selection.value)) return;
    const ttl = Date.parse(p.expires_at) - Date.now();
    if (!['b1', 'b2'].includes(p.route) || !p.confirmed_digest || !(ttl > 0) || (p.cap_cents !== null && !whole(p.cap_cents))) throw new Error('未取得有效的冻结预览。');
    frozen.value = { selection: input, preview: p };
    expiryTimer = setTimeout(() => { expired.value = true; }, Math.min(ttl, 2_147_483_647));
    if (modalMode.value) {
      modalOpen.value = false;
      emit('preview-ready');
    }
  } catch (e) {
    if (g !== epoch) return;
    if (!(await handleConflict(e))) error.value = `无法预览退席：${alertText(e)}`;
  } finally { if (g === epoch) busy.value = false; }
}
async function handleConflict(e: unknown) {
  if (!(e instanceof ApiError) || ![401, 403, 404, 409, 410, 422].includes(e.status)) return false;
  // An idempotency conflict does not settle an earlier write.
  if (e.code?.includes('key_conflict')) return false;
  attempt.value = undefined;
  clearPreview();
  error.value = isUnknown(e.code) ? '结果未知，请先到原申请核对。' : e.status === 409 ? '可办范围或版本已变化，请核对最新资料并重新确认。' : `当前不能办理：${alertText(e)}`;
  const refreshedEpoch = epoch + 1;
  await refresh(original.value || '', true);
  if (epoch === refreshedEpoch && isUnknown(e.code)) reconcile.value = true;
  return true;
}
async function confirm() {
  if (props.disabled || busy.value) return;
  if (attempt.value) { await submitAttempt(attempt.value); return; }
  const p = frozen.value;
  if (confirmBlockReason.value || !p || Date.parse(p.preview.expires_at) <= Date.now()) return;
  await submitAttempt({ path: `${base.value}/seat-refunds`, key: crypto.randomUUID(),
    body: JSON.stringify({ ...p.selection, confirmed_digest: p.preview.confirmed_digest }) });
}
const eligible = (row: Review) => row.can_resolve === true && row.status === 'manual_review_required' &&
  !reconcile.value && row.refund_status !== 'outcome_unknown' &&
  !cases.value.some((entry) => entry.case_id === row.case_id && outcomeUnknown(entry)) &&
  whole(row.version) && row.version >= 1;
const review = computed(() => reviews.value.find((row) => row.review_id === selectedReview.value && eligible(row)));
const decisionBlockReason = computed(() => {
  const row = review.value;
  const text = decisionReason.value.trim();
  if (!row) return '当前身份没有可裁决的核定单，请核对当前权限或单据状态。';
  if (decision.value === 'approve') {
    if (!whole(row.cap_cents) || row.cap_cents === 0) return '没有已核实的可批准金额，请先核对核定上限。';
    if (!whole(amount.value) || amount.value === 0) return '请填写大于零的核定金额（整数分）。';
    if (amount.value > row.cap_cents) return `核定金额不得超过 ${money(row.cap_cents)}。`;
  }
  if (!text) return '请填写裁决理由。';
  if (text.length > 500) return '裁决理由不能超过 500 字。';
  return '';
});
const decisionBody = computed<Decision | undefined>(() => {
  const row = review.value;
  if (!row || decisionBlockReason.value) return;
  return { expected_version: row.version, decision: decision.value, reason: decisionReason.value.trim(),
    ...(decision.value === 'approve' ? { amount_cents: amount.value as number } : {}) };
});
async function resolveReview() {
  if (props.disabled || busy.value) return;
  if (attempt.value) { await submitAttempt(attempt.value); return; }
  const row = review.value, body = decisionBody.value;
  if (!row || !body) return;
  const g = epoch;
  busy.value = true;
  error.value = '';
  try {
    const latest = await props.api(reviewsPath.value);
    if (g !== epoch) return;
    financeRows(latest);
    const fresh = review.value;
    if (!fresh || fresh.version !== body.expected_version || fresh.cap_cents !== row.cap_cents ||
        JSON.stringify(body) !== JSON.stringify(decisionBody.value) || props.disabled) {
      clearDecision();
      error.value = '裁决资格、金额上限或版本已变化，请核对最新资料。';
      return;
    }
    busy.value = false;
    await submitAttempt({ path: `/v1/procurement/manual-reviews/${encodeURIComponent(row.review_id)}/resolve`,
      key: crypto.randomUUID(), body: JSON.stringify(body) });
  } catch (e) {
    if (g !== epoch) return;
    reviews.value = [];
    cases.value = [];
    clearDecision();
    error.value = `无法确认当前裁决资格：${alertText(e)}`;
  } finally { if (g === epoch) busy.value = false; }
}
async function submitAttempt(a: Attempt) {
  if (props.disabled || busy.value) return;
  const g = epoch;
  const isFinance = finance.value;
  attempt.value = a;
  busy.value = true;
  error.value = '';
  try {
    const result = await props.api(a.path, write(a.body, a.key));
    if (g !== epoch) return;
    if (isFinance) {
      if (result?.review_id !== selectedReview.value || !['approved', 'rejected'].includes(result.status) || !whole(result.version)) throw new Error('裁决回执未核实。');
      notice.value = result.status === 'approved' ? '已核定，等待独立审批及退款收据。尚未确认回账。' : '已拒绝。本次未退款。';
    } else {
      const input = JSON.parse(a.body) as Selection;
      if (!result?.case_id || (result.request_id && result.request_id !== input.request_id) || result.order_id !== input.order_id ||
          !Object.hasOwn(stateLabels, result.status)) throw new Error('退席申请回执未核实。');
      receipt.value = { ...result, request_id: input.request_id, refund_request_id: undefined, stops: undefined };
      notice.value = `已记录退席申请 ${result.case_id}。`;
    }
    attempt.value = undefined;
    if (isFinance) await refreshAfterFinanceAction();
    else await refresh(original.value || '');
  } catch (e) {
    if (g !== epoch) return;
    if (!(await handleConflict(e))) error.value = `办理结果未核实，请按原确认重试：${alertText(e)}`;
  } finally { if (g === epoch) busy.value = false; }
}
function stopPath(row: RefundCase, stop: Stop) {
  const path = `/v1/assistant/seat-refund-cases/${encodeURIComponent(row.case_id)}/stops/${encodeURIComponent(stop.seat_id)}`;
  return finance.value && !reconcile.value && row.status === 'pending_stop' && !outcomeUnknown(row) &&
    stop.status === 'pending_asset_review' && stop.can_handle_stop === true &&
    !stop.request_id && stop.handle_url === path ? path : undefined;
}
async function inspectStop(row: RefundCase, stop: Stop) {
  const path = stopPath(row, stop);
  if (!path || locked.value) return;
  const g = epoch;
  busy.value = true;
  error.value = '';
  stopCheck.value = undefined;
  try {
    const current = await props.api(path);
    if (g !== epoch) return;
    if (current.seat_id !== stop.seat_id || current.status !== 'pending_asset_review' || current.request_id ||
        !current.holder_person_id || !/^[a-f0-9]{64}$/i.test(current.resource_version)) {
      await refresh();
      return;
    }
    stopCheck.value = { path, seat_id: current.seat_id, holder_person_id: current.holder_person_id, resource_version: current.resource_version };
  } catch (e) {
    if (g === epoch) {
      error.value = `无法核对停用资格或席位版本：${alertText(e)}`;
      await refresh('', true);
    }
  } finally { if (g === epoch) busy.value = false; }
}
async function confirmStop() {
  const checked = stopCheck.value;
  if (!checked || locked.value) return;
  const g = epoch;
  busy.value = true;
  error.value = '';
  try {
    const result = await props.api(checked.path, write(JSON.stringify({ resource_version: checked.resource_version })));
    if (g !== epoch) return;
    if (result?.seat_id !== checked.seat_id || !result.request_id) throw new Error('未取得停用审批回执。');
    notice.value = '已关联独立停用审批；席位尚未确认停用，未退款。';
    await refreshAfterFinanceAction();
  } catch (e) {
    if (g !== epoch) return;
    error.value = `停用申请状态待核对：${alertText(e)}`;
    await refresh('', true);
  } finally { if (g === epoch) busy.value = false; }
}
onBeforeUnmount(() => { epoch++; clearPreview(); });
</script>

<template>
  <template v-if="modalMode">
    <section class="seat-refund refund-inline-bar" aria-label="按席申请退款" :aria-busy="busy">
      <p class="refund-inline-note">
        {{ frozen ? '已核对退席方案，请在右侧窗口确认提交。' : notice || '请在弹窗中填写按席退款信息，核对后将在右侧展示退款申请详情。' }}
      </p>
      <div class="refund-inline-actions">
        <button type="button" class="primary-btn" :disabled="busy" @click="modalOpen = true">
          {{ frozen ? '修改退款信息' : '填写退席退款申请' }}
        </button>
        <button v-if="frozen || progress.length || attempt || error || notice" type="button" class="quiet-btn" @click="emit('open-detail')">
          查看右侧退款详情
        </button>
      </div>
      <div
        v-if="modalOpen"
        class="refund-modal-backdrop"
        role="dialog"
        aria-modal="true"
        aria-label="按席申请退款"
        @click.self="modalOpen = false"
        @keydown.esc.stop="modalOpen = false"
      >
        <div class="refund-modal">
          <div class="refund-modal-head">
            <h3>按席申请退款</h3>
            <button type="button" class="quiet-btn" @click="modalOpen = false">关闭</button>
          </div>
          <div class="refund-modal-body">
            <p v-if="error" role="alert">{{ error }}</p>
            <p v-if="notice" role="status">{{ notice }}</p>
            <p v-if="busy && !view && !progress.length" role="status">正在读取当前退款资料。</p>
            <p v-if="unknown" role="status">存在结果未知的原单操作，不能确认退席退款。</p>
            <a v-if="unknown && original" :href="approvalLink(original)">到原申请核对分配结果</a>
            <template v-if="view">
              <label v-if="view.sources.length > 1 || view.status === 'choose_request'">原申请
                <select :value="view.request_id || ''" :disabled="locked" @change="refresh(($event.target as HTMLSelectElement).value)">
                  <option value="" disabled>请选择</option>
                  <option v-for="row in view.sources" :key="row.request_id" :value="row.request_id">{{ row.request_id }}</option>
                </select>
              </label>
              <label v-if="view.orders.length">实付订单
                <select v-model="orderId" :disabled="locked">
                  <option value="" disabled>请选择</option>
                  <option v-for="row in view.orders" :key="row.order_id" :value="row.order_id">{{ row.order_id }} · {{ row.item_id }}</option>
                </select>
              </label>
              <template v-if="order">
                <div class="refund-facts">
                  <p>已退款席数：{{ order.refunded_count ?? '未核实' }}</p>
                  <p>单席参考上限：{{ order.reference_unit_cap_cents == null ? '未核实' : money(order.reference_unit_cap_cents) }}</p>
                </div>
                <p v-if="order.blocked_reason && !unknown">该订单当前不能按席办理。</p>
                <fieldset :disabled="locked || unknown || view.status !== 'ready' || !!order.blocked_reason">
                  <legend>具体席位</legend>
                  <label v-for="row in order.seats" :key="row.seat_id" class="refund-seat">
                    <input v-model="seatIds" type="checkbox" :value="row.seat_id" :disabled="!allowedSeats.has(row.seat_id)" />
                    <span>{{ row.seat_id }} · {{ row.status === 'active' ? '活跃' : row.status === 'inactive' ? '已停用' : '已退款' }}<template v-if="row.holder_person_id"> · {{ row.holder_person_id }}</template></span>
                  </label>
                  <p v-if="!order.seats.length">没有可见的具体席位。</p>
                </fieldset>
                <label>未分配数量（可办 {{ order.unassigned_count ?? '未核实' }} 席）
                  <input v-model.number="units" type="number" min="0" step="1" :max="order.unassigned_count ?? 0" :disabled="locked || unknown || !order.unassigned_count || !!order.blocked_reason" />
                </label>
                <label>退席理由<textarea v-model="reason" maxlength="500" :disabled="locked || unknown || !!order.blocked_reason" /></label>
              </template>
              <p v-if="previewBlockReason && !unknown && !attempt" role="status">{{ previewBlockReason }}</p>
            </template>
          </div>
          <div class="refund-modal-foot">
            <button type="button" class="quiet-btn" @click="modalOpen = false">取消</button>
            <button v-if="view && !attempt && view.status === 'ready' && !unknown" type="button" class="primary-btn" :disabled="!!previewBlockReason" @click="preview">核对退席方案</button>
          </div>
        </div>
      </div>
    </section>

    <Teleport v-if="draftTarget" :to="draftTarget">
      <section class="seat-refund refund-sidepane" aria-label="退款申请详情" :aria-busy="busy">
        <p v-if="error && !modalOpen" role="alert">{{ error }}</p>
        <p v-if="notice && !modalOpen" role="status">{{ notice }}</p>
        <p v-if="unknown && !modalOpen" role="status">存在结果未知的原单操作，不能确认退席退款。</p>
        <a v-if="unknown && original && !modalOpen" :href="approvalLink(original)">到原申请核对分配结果</a>

        <section v-if="frozen" class="refund-preview-card" aria-label="退席冻结预览">
          <dl class="facts">
            <div><dt>原申请</dt><dd>{{ frozen.selection.request_id }}</dd></div>
            <div><dt>实付订单</dt><dd>{{ frozen.selection.order_id }}</dd></div>
            <div><dt>具体席位</dt><dd>{{ frozen.selection.seat_ids.join('、') || '无' }}</dd></div>
            <div><dt>未分配席数</dt><dd>{{ frozen.selection.unassigned_count }} 席</dd></div>
            <div><dt>退席理由</dt><dd>{{ frozen.selection.reason }}</dd></div>
            <div><dt>参考上限</dt><dd>{{ frozen.preview.cap_cents == null ? '未核实' : money(frozen.preview.cap_cents) }}（不是已批准金额）</dd></div>
            <div><dt>审批说明</dt><dd>{{ frozen.preview.route === 'b1' ? '提交后须上级主管确认及独立财务审批。' : '须核实所选席位的停用结果，再由独立财务核定最终金额，并经上级主管与财务审批。' }}</dd></div>
          </dl>
          <p v-if="!attempt && confirmBlockReason" role="status">{{ confirmBlockReason }}</p>
          <div class="refund-side-actions">
            <button v-if="!attempt" type="button" class="primary-btn" :disabled="!!confirmBlockReason" @click="confirm">确认提交退席申请</button>
            <button type="button" class="quiet-btn" :disabled="busy" @click="modalOpen = true">修改退款信息</button>
          </div>
        </section>
        <div v-else-if="!attempt" class="refund-side-empty">
          <p class="muted">当前尚未核对新的退席方案，可打开弹窗填写并核对。</p>
          <button type="button" class="primary-btn" :disabled="busy" @click="modalOpen = true">填写退席退款申请</button>
        </div>

        <p v-if="attempt" role="status">{{ retryBlockReason || attemptNote }}</p>
        <button v-if="attempt" type="button" class="primary-btn" :disabled="!!retryBlockReason" @click="submitAttempt(attempt)">按原确认重试</button>

        <section v-if="progress.length" class="refund-progress-box">
          <h4>退席案件进度</h4>
          <ul aria-label="退席案件进度">
            <li v-for="row in progress" :key="row.case_id">
              {{ row.order_id }} · {{ row.seat_units }} 席 · {{ progressLabel(row) }}
              <a v-if="row.refund_request_id" :href="approvalLink(row.refund_request_id)">查看退款执行单</a>
              <ul v-if="row.stops?.length">
                <li v-for="stop in row.stops" :key="stop.seat_id">{{ stop.seat_id }} · {{ label(stop.status) }}
                  <a v-if="stop.request_id" :href="approvalLink(stop.request_id)">查看停用申请</a>
                </li>
              </ul>
            </li>
          </ul>
        </section>
        <p v-else-if="(view || error || progress.length) && lockReason" role="status">{{ lockReason }}</p>
        <button v-if="!attempt && (view || error || progress.length)" type="button" :disabled="locked" @click="refresh(original || '')">刷新退席资料</button>
      </section>
    </Teleport>
  </template>

  <section v-else-if="!finance || busy || error || notice || progress.length || reviews.length" class="seat-refund" :aria-label="finance ? '退席退款进度与核定' : '按席申请退款'" :aria-busy="busy">
    <h3>{{ finance ? '退席退款进度与核定' : '按席申请退款' }}</h3>
    <p v-if="error" role="alert">{{ error }}</p>
    <p v-if="notice" role="status">{{ notice }}</p>
    <p v-if="busy && !view && !progress.length && !reviews.length" role="status">正在读取当前退款资料。</p>
    <p v-if="unknown" role="status">存在结果未知的原单操作，不能确认退席退款。</p>
    <a v-if="unknown && original" :href="approvalLink(original)">到原申请核对分配结果</a>
    <template v-if="!finance && view">
      <label v-if="view.sources.length > 1 || view.status === 'choose_request'">原申请
        <select :value="view.request_id || ''" :disabled="locked" @change="refresh(($event.target as HTMLSelectElement).value)">
          <option value="" disabled>请选择</option>
          <option v-for="row in view.sources" :key="row.request_id" :value="row.request_id">{{ row.request_id }}</option>
        </select>
      </label>
      <label v-if="view.orders.length">实付订单
        <select v-model="orderId" :disabled="locked">
          <option value="" disabled>请选择</option>
          <option v-for="row in view.orders" :key="row.order_id" :value="row.order_id">{{ row.order_id }} · {{ row.item_id }}</option>
        </select>
      </label>
      <template v-if="order">
        <div class="refund-facts">
          <p>已退款席数：{{ order.refunded_count ?? '未核实' }}</p>
          <p>单席参考上限：{{ order.reference_unit_cap_cents == null ? '未核实' : money(order.reference_unit_cap_cents) }}</p>
        </div>
        <p v-if="order.blocked_reason && !unknown">该订单当前不能按席办理。</p>
        <fieldset :disabled="locked || unknown || view.status !== 'ready' || !!order.blocked_reason">
          <legend>具体席位</legend>
          <label v-for="row in order.seats" :key="row.seat_id" class="refund-seat">
            <input v-model="seatIds" type="checkbox" :value="row.seat_id" :disabled="!allowedSeats.has(row.seat_id)" />
            <span>{{ row.seat_id }} · {{ row.status === 'active' ? '活跃' : row.status === 'inactive' ? '已停用' : '已退款' }}<template v-if="row.holder_person_id"> · {{ row.holder_person_id }}</template></span>
          </label>
          <p v-if="!order.seats.length">没有可见的具体席位。</p>
        </fieldset>
        <label>未分配数量（可办 {{ order.unassigned_count ?? '未核实' }} 席）
          <input v-model.number="units" type="number" min="0" step="1" :max="order.unassigned_count ?? 0" :disabled="locked || unknown || !order.unassigned_count || !!order.blocked_reason" />
        </label>
        <label>退席理由<textarea v-model="reason" maxlength="500" :disabled="locked || unknown || !!order.blocked_reason" /></label>
      </template>
      <p v-if="previewBlockReason && !unknown && !attempt" role="status">{{ previewBlockReason }}</p>
      <button v-if="!attempt && view.status === 'ready' && !unknown" type="button" :disabled="!!previewBlockReason" @click="preview">核对退席方案</button>
      <section v-if="frozen" aria-label="退席冻结预览">
        <p>订单 {{ frozen.selection.order_id }} · 具体席位 {{ frozen.selection.seat_ids.join('、') || '无' }} · 未分配 {{ frozen.selection.unassigned_count }} 席</p>
        <p>本次参考上限：{{ frozen.preview.cap_cents == null ? '未核实' : money(frozen.preview.cap_cents) }}，不是已批准金额。</p>
        <p>{{ frozen.preview.route === 'b1' ? '提交后须主管确认及独立财务审批。' : '须核实所选席位的停用结果，再由独立财务核定最终金额。' }}</p>
        <p v-if="!attempt && confirmBlockReason" role="status">{{ confirmBlockReason }}</p>
        <button v-if="!attempt" type="button" :disabled="!!confirmBlockReason" @click="confirm">确认提交退席申请</button>
      </section>
    </template>

    <ul v-if="progress.length" aria-label="退席案件进度">
      <li v-for="row in progress" :key="row.case_id">
        {{ row.order_id }} · {{ row.seat_units }} 席 · {{ progressLabel(row) }}
        <a v-if="row.refund_request_id" :href="approvalLink(row.refund_request_id)">查看退款执行单</a>
        <ul v-if="row.stops?.length">
          <li v-for="stop in row.stops" :key="stop.seat_id">{{ stop.seat_id }} · {{ label(stop.status) }}
            <a v-if="stop.request_id" :href="approvalLink(stop.request_id)">查看停用申请</a>
            <p v-if="stopPath(row, stop) && lockReason" role="status">{{ lockReason }}</p>
            <button v-if="stopPath(row, stop)" type="button" :disabled="locked" @click="inspectStop(row, stop)">核对停用席位 {{ stop.seat_id }}</button>
          </li>
        </ul>
      </li>
    </ul>
    <section v-if="stopCheck" aria-label="待确认停用席位">
      <p>席位 {{ stopCheck.seat_id }} · 当前持有人 {{ stopCheck.holder_person_id }}</p>
      <p v-if="lockReason" role="status">{{ lockReason }}</p>
      <button type="button" :disabled="locked" @click="confirmStop">确认提交独立停用审批</button>
      <button type="button" :disabled="locked" @click="stopCheck = undefined">取消确认</button>
    </section>
    <template v-if="finance">
      <ul v-if="reviews.length" aria-label="财务核定记录">
        <li v-for="row in reviews" :key="row.review_id">
          <span>核定单 {{ row.review_id }}</span> · {{ reviewLabels[row.status] || '财务裁决状态待核对' }}<template v-if="row.approved_cents != null"> · 核定 {{ money(row.approved_cents) }}</template>
          <a v-if="row.execution_request_id" :href="approvalLink(row.execution_request_id)">查看退款执行单</a>
          <p v-if="eligible(row) && !attempt && lockReason" role="status">{{ lockReason }}</p>
          <button v-if="eligible(row) && !attempt" type="button" :disabled="locked" @click="clearDecision(); selectedReview = row.review_id">在线核定 {{ row.review_id }}</button>
        </li>
      </ul>
      <form v-if="review" aria-label="独立财务裁决" @submit.prevent="resolveReview">
        <p>核定上限 {{ review.cap_cents == null ? '未核实' : money(review.cap_cents) }} · 版本 {{ review.version }}</p>
        <fieldset :disabled="locked">
          <legend>裁决</legend>
          <label><input v-model="decision" name="refund-decision" type="radio" value="approve" />批准</label>
          <label><input v-model="decision" name="refund-decision" type="radio" value="reject" />拒绝</label>
          <label v-if="decision === 'approve'">核定金额（整数分）<input v-model.number="amount" type="number" min="1" step="1" :max="review.cap_cents" /></label>
          <label>裁决理由<textarea v-model="decisionReason" maxlength="500" /></label>
        </fieldset>
        <p v-if="!attempt && (lockReason || decisionBlockReason)" role="status">{{ lockReason || decisionBlockReason }}</p>
        <button v-if="!attempt" type="submit" :disabled="locked || !!decisionBlockReason">确认财务裁决</button>
      </form>
    </template>
    <p v-if="attempt" role="status">{{ retryBlockReason || attemptNote }}</p>
    <button v-if="attempt" type="button" :disabled="!!retryBlockReason" @click="submitAttempt(attempt)">按原确认重试</button>
    <p v-else-if="(view || error || reviews.length || progress.length) && lockReason" role="status">{{ lockReason }}</p>
    <button v-if="!attempt && (view || error || reviews.length || progress.length)" type="button" :disabled="locked" @click="refresh(original || '')">刷新退席资料</button>
  </section>
</template>

<style scoped>
.seat-refund { display: grid; gap: .65rem; margin-block: 1rem; overflow-wrap: anywhere; }
.seat-refund h3, .seat-refund h4, .seat-refund p, .seat-refund ul { margin-block: 0; }
.seat-refund select, .seat-refund input, .seat-refund button { max-width: 100%; justify-self: start; }
.seat-refund form, .refund-facts { display: grid; gap: .5rem; }
.refund-facts { grid-template-columns: repeat(auto-fit, minmax(min(100%, 13rem), 1fr)); }
.seat-refund label { display: grid; gap: .25rem; }
.seat-refund .refund-seat { display: flex; align-items: baseline; gap: .5rem; }
.seat-refund li + li { margin-block-start: .4rem; }
.refund-inline-bar { margin-block: .5rem; padding: .65rem .85rem; border: 1px solid var(--rule, #d8e1ec); border-radius: 8px; background: var(--band, #f7f9fc); }
.refund-inline-note { font-size: 13px; color: var(--ink-2, #4d5d73); }
.refund-inline-actions, .refund-side-actions { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
.refund-sidepane { margin-block: 12px 0; gap: 12px; }
.refund-preview-card { display: grid; gap: 12px; }
.refund-side-empty { display: grid; gap: 8px; justify-items: start; }
.refund-progress-box { display: grid; gap: 8px; padding-top: 12px; border-top: 1px solid var(--rule-soft, #e6ecf2); }
.refund-progress-box h4 { font-size: 14px; font-weight: 600; }
.refund-modal-backdrop { position: fixed; inset: 0; z-index: 200; display: grid; place-items: center; padding: 16px; background: rgba(15, 23, 42, .42); }
.refund-modal { display: flex; flex-direction: column; width: min(560px, 100%); max-height: calc(100dvh - 32px); border: 1px solid var(--rule, #d8e1ec); border-radius: 10px; background: #fff; box-shadow: 0 20px 48px rgba(15, 23, 42, .22); overflow: hidden; }
.refund-modal-head { display: flex; align-items: center; justify-content: space-between; gap: 12px; padding: 14px 20px; border-bottom: 1px solid var(--col-line, #e2e8f0); }
.refund-modal-head h3 { font-size: 16px; font-weight: 600; }
.refund-modal-body { display: grid; gap: 12px; padding: 16px 20px; overflow: auto; }
.refund-modal-body select, .refund-modal-body textarea, .refund-modal-body input[type="number"] { width: 100%; justify-self: stretch; }
.refund-modal-body textarea { min-height: 76px; resize: vertical; }
.refund-modal-foot { display: flex; justify-content: flex-end; gap: 8px; padding: 12px 20px; border-top: 1px solid var(--col-line, #e2e8f0); background: var(--band, #f7f9fc); }
</style>