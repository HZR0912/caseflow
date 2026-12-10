<script setup lang="ts">
import ProcurementOutcome from './ProcurementOutcome.vue';
import SeatRefundForm from './SeatRefundForm.vue';
import BusinessSummary from './BusinessSummary.vue';
import Field from './Field.vue';
import DataState from './DataState.vue';
import { money, yuanToCents, centsToYuan } from './money';
import { computed, onMounted, onUnmounted, ref, watch } from "vue";
import EvidenceExcerpt from "./EvidenceExcerpt.vue";
import { ApiError } from "./session";
import {
  clearWorkspaceAttempt,
  persistWorkspaceAttempt,
  procurementWorkspacePath,
  readWorkspaceAttempt,
  workspaceAttemptSlot,
  type ProcurementWorkspaceState,
  type WorkspaceSubmitAttempt,
} from "./procurement-workspace-draft";
import CorrectionPanel from "./CorrectionPanel.vue";
import StageTimeline from "./StageTimeline.vue";
import PlanDag from "./PlanDag.vue";
import {
  labels,
  waitingReason,
  operationName,
  nextAction,
  isProcurementClosed,
  manualClosureCounts,
  manualClosureLabel,
  useManualClosure,
  stageName,
} from "./workflow";
const props = defineProps<{
  api: (path: string, init?: RequestInit) => Promise<any>;
  identity: any;
  correction?: any;
  initialPurpose?: string;
  conversationId?: string;
  mode?: 'procurement' | 'ledger' | 'rules';
}>();
const emit = defineEmits<{ returnToConversation: [conversationId: string] }>();
const workspaceState = ref<ProcurementWorkspaceState & {
  structured?: true;
  pending_quantity_item_ids?: string[];
}>();
const workspacePath = computed(() =>
  props.conversationId ? procurementWorkspacePath(props.conversationId) : undefined,
);
const editableWorkspace = computed(() =>
  !!workspaceState.value?.draft && !workspaceState.value.request_ref &&
  (workspaceState.value.draft.assignment_intent === "buy_then_assign" ||
    (workspaceState.value.structured && workspaceState.value.draft.lines.length > 1)),
);
const structuredWorkspaceEdit = computed(() => !!workspaceState.value?.structured && !revisedFrom.value);
type StructuredQuote = {
  lines: { item_id: string; quantity: number; reuse: number; purchase: number; quote: { quote: string; total_cents: number } | null }[];
  total_cents: number;
  allocation_digest: string;
};
const structuredQuote = ref<StructuredQuote>();
const workspaceQuoteSignature = ref("");
const workspaceWriteFenced = ref(false);
const workspaceRetryAvailable = ref(false);
const workspaceSlot = computed(() => workspaceAttemptSlot(props.identity?.tenant, props.identity?.id, props.conversationId));
let workspaceAttempt: WorkspaceSubmitAttempt | undefined;
let workspaceStorageBlocked = false;
const workspaceReady = computed(() => !workspaceWriteFenced.value && editableWorkspace.value &&
  workspaceQuoteSignature.value !== "" &&
  workspaceQuoteSignature.value === JSON.stringify(editedDemand()) &&
  (workspaceState.value?.draft?.budget_cents == null ||
    total.value <= workspaceState.value.draft.budget_cents));
function returnToConversation() {
  if (props.conversationId) emit("returnToConversation", props.conversationId);
}
type Line = {
  item_id: string;
  quantity: number;
  assignee_ids: string[];
  quote: any;
  reuse_order_id?: string;
  reuse?: boolean;
};
const items = ref<any[]>([]),
  people = ref<any[]>([]),
  requests = ref<any[]>([]),
  selected = ref<any>(null);
const pendingQuantityItems = computed(() =>
  (workspaceState.value?.pending_quantity_item_ids ?? []).map((id) =>
    items.value.find((item) => item.item_id === id)?.name || id,
  ),
);
const activeRequests = computed(() => requests.value.filter(row => !isProcurementClosed(row)));
const closedRequests = computed(() => requests.value.filter(row => row.manual_closure));
const selectedClosed = computed(() => isProcurementClosed(selected.value));
const canCheckLateReceipts = computed(() => selectedClosed.value && Boolean(selected.value?.can_check_late_receipts));
const {
  eligible: canManualClose, reason: closureReason, error: closureError, submit: closeManually,
} = useManualClosure(() => selected.value, () => JSON.stringify(props.identity), props.api);
const account = ref<any>(null),
  policy = ref<any>(null),
  caps = ref<any>({});
const entries = ref<any[]>([]),
  nextAfter = ref<number | null>(null);
const licenses = ref<any[]>([]),
  manualReviews = ref<any[]>([]);
const exceptionReason = ref(""),
  refundOrder = ref(""),
  refundAmount = ref(1),
  refundReason = ref("");
const onboardingPeople = ref<any[]>([]),
  onboardingIds = ref<string[]>([]);
const lines = ref<Line[]>([
  { item_id: "", quantity: 1, assignee_ids: [], quote: null },
]);
const purpose = ref(""),
  department = ref(""),
  reason = ref(""),
  error = ref(""),
  notice = ref<string | { notCommittedRequestId: string }>(""),
  busy = ref(false);
const reviewedScope = ref<{payment_proof?: string; available?: boolean; paid_cents: number; orders?: {item_id: string; quantity: number}[]}>();
const revisedFrom = ref<string | null>(null),
  thresholdYuan = ref('5000.00'),
  policyReason = ref(""),
  effectiveAt = ref("");
const revisionPurpose = ref(""),
  revisionDepartment = ref(""),
  revisionExceptionReason = ref(""),
  revisionLines = ref<Line[]>([]);
const editingPurpose = computed({
  get: () => (revisedFrom.value ? revisionPurpose.value : purpose.value),
  set: (value: string) => {
    if (revisedFrom.value) revisionPurpose.value = value;
    else purpose.value = value;
  },
});
const editingDepartment = computed({
  get: () => (revisedFrom.value ? revisionDepartment.value : department.value),
  set: (value: string) => {
    if (revisedFrom.value) revisionDepartment.value = value;
    else department.value = value;
  },
});
const editingExceptionReason = computed({
  get: () => (revisedFrom.value ? revisionExceptionReason.value : exceptionReason.value),
  set: (value: string) => {
    if (revisedFrom.value) revisionExceptionReason.value = value;
    else exceptionReason.value = value;
  },
});
const editingLines = computed(() => (revisedFrom.value ? revisionLines.value : lines.value));
const exceedsPaidQuantity = computed(() => !!revisedFrom.value &&
  revisionLines.value.some(line => reviewedScope.value?.orders?.some(
    (o: {item_id: string; quantity: number}) => o.item_id === line.item_id && line.quantity > o.quantity,
  )));
const allocationMessages: Record<string, string> = {
  procurement_allocation_review_changed: '本批用途、接收账号或审批规则已变化，请重新核对。',
  procurement_allocation_unique_order_required: '无法确定唯一的原付款订单。',
  procurement_revision_already_replaced: '已有其他修订，不能沿此原订单分配。',
  procurement_order_receipt_unproven: '原订单或席位收据缺失，或与执行记录不符。',
  procurement_existing_effects_require_original_reconciliation: '执行结果未知或与收据矛盾。',
  procurement_allocation_verification_unavailable: '供应方暂不可核实，待核对席位保持不变，未重发分配。',
  procurement_allocation_read_forbidden: '无权核对此申请的分配结果。',
  procurement_allocation_batch_in_progress: '上一批仍在审批或执行中。',
  procurement_payment_changed: '原付款凭证已变化，请重新核对。',
  procurement_assignee_already_licensed: '接收人已持有该许可，请重新选择。',
  procurement_assignee_mapping_required: '接收人没有唯一可用的许可账号。',
  procurement_department_forbidden: '无权为该部门分配席位。',
  procurement_assignee_forbidden: '接收人不在可分配范围内。',
  procurement_assignee_quantity_invalid: '每个席位须对应一名不重复的接收人。',
  procurement_reuse_license_capacity_changed: '原订单剩余席位不足。',
  procurement_reuse_license_unqualified: '原订单许可已过期或不符合本部门的分配条件。',
  approval_read_forbidden: '无权查看关联申请，请联系该申请的负责人。',
};
// Only refusals from submission validation, before a new request or manual review commits.
// A replay conflict, a lookup failure, or an authority/checkpoint error does not prove non-commit.
const PRE_WRITE_REFUSAL_CODES = new Set([
  'creation_key_reserved', 'procurement_parent_required', 'procurement_revision_requester_required',
  'procurement_revision_standalone_required', 'procurement_allocation_standalone_required',
  'procurement_refund_requester_or_finance_required', 'procurement_supplier_tenant_mismatch',
  'procurement_org_membership_required', 'procurement_department_unknown', 'procurement_department_forbidden',
  'procurement_assignee_quantity_invalid', 'procurement_assignee_forbidden', 'procurement_assignee_mapping_required',
  'procurement_assignee_already_licensed', 'procurement_onboarding_demand_scope_invalid',
  'procurement_onboarding_hr_confirmation_required', 'procurement_lead_exception_explanation_required',
  'procurement_threshold_invalid', 'procurement_threshold_reason_required',
  'procurement_threshold_timezone_required', 'procurement_threshold_past_effective_time',
  'procurement_duplicate_item', 'procurement_duplicate_reuse_order', 'procurement_reuse_assignee_invalid',
  'procurement_mixed_revision_requires_original_reuse', 'procurement_reuse_license_capacity_changed',
  'procurement_reuse_license_unqualified', 'procurement_no_remaining_actions',
  'procurement_explicit_quote_confirmation_required', 'procurement_quote_binding_mismatch',
  'procurement_quote_changed_or_expired', 'procurement_quote_changed_before_submit', 'procurement_quote_expired',
  'procurement_seat_capacity_insufficient', 'procurement_revision_source_invalid',
  'procurement_revision_already_replaced', 'procurement_order_receipt_unproven', 'procurement_retained_effect_changed',
  'procurement_existing_effects_require_original_reconciliation', 'procurement_allocation_review_changed',
  'procurement_allocation_unique_order_required', 'procurement_allocation_original_license_required',
  'procurement_allocation_batch_in_progress', 'procurement_payment_changed',
  'procurement_revision_target_exceeds_paid_license', 'procurement_paid_item_requires_original_license_reuse',
  'procurement_order_not_in_original_request', 'procurement_original_payment_changed',
  'procurement_original_payment_receipt_required', 'procurement_refund_manual_finance_owner_required',
  'refund_exceeds_payment', 'correction_requester_required', 'correction_business_mismatch',
  'correction_procurement_source_mismatch', 'correction_refund_source_mismatch',
  'correction_existing_effects_require_scoped_reconciliation',
]);
const batchPeople = ref<string[]>([]);
const batchReview = ref<{ signature: string; token: string; amount: number; payable: number; finance: boolean }>();
function hasPendingVerification(request: any) {
  const result = request?.procurement_result;
  return (result?.pending_verification_seats || 0) > 0 || (result?.pending_verification || []).length > 0;
}
const selectedHasPendingVerification = computed(() => hasPendingVerification(selected.value));
const refundableOrders = computed<string[]>(() => {
  const row = selected.value;
  if (!row || selectedHasPendingVerification.value) return [];
  if (Array.isArray(row.refundable_orders)) return row.refundable_orders;
  return row.procurement_result?.orders || [];
});
watch(refundableOrders, orders => {
  if (!orders.includes(refundOrder.value)) refundOrder.value = orders[0] || "";
});
const canRevise = computed(() => {
  const row = selected.value;
  const linkedOriginal = workspacePath.value && (!workspaceState.value || row?.id === workspaceState.value.request_ref?.id);
  if (linkedOriginal || !row || selectedClosed.value || selectedHasPendingVerification.value || !caps.value.can_create) return false;
  if (typeof row.can_revise === "boolean") return row.can_revise;
  return (
    row.requester === props.identity.id &&
    !row.snapshot?.procurement?.refund &&
    !row.snapshot?.onboarding_p5 &&
    row.status !== "succeeded" &&
    !(row.procurement_relations || []).some(
      (r: any) => r.direction === "successor" && r.kind === "revision",
    )
  );
});
watch(() => Boolean(revisedFrom.value) && (
  !caps.value.can_create || (revisedFrom.value === selected.value?.id && !canRevise.value)
), (blocked) => {
  if (!blocked) return;
  revisedFrom.value = null;
  revisionPurpose.value = "";
  revisionDepartment.value = "";
  revisionExceptionReason.value = "";
  revisionLines.value = [];
  reviewedScope.value = undefined;
});
const canCheckAllocation = computed(() => !selectedClosed.value && Boolean(selected.value?.can_check_allocation));
const allocationCheckGeneration = ref<number>();
const canAllocate = computed(() => {
  const row = selected.value;
  const scope = row?.allocation_scope;
  return !selectedClosed.value && !selectedHasPendingVerification.value && scope?.available === true && scope.order_id && scope.item_id && row.revision_scope?.payment_proof &&
    row.requester === props.identity.id && caps.value.can_create && !correction.value;
});
const canContinueViaRevision = computed(() => (
  canRevise.value && selected.value?.allocation_scope?.reason === 'procurement_allocation_unique_order_required'
));
const displayNotice = computed(() => {
  const current = notice.value;
  if (typeof current === 'string') return current;
  if (current.notCommittedRequestId !== selected.value?.id) return '';
  // Keep the settled result, but use current eligibility for the next action.
  if (canAllocate.value) return '已核实本次分配未成功，该席位已恢复办理入口。';
  if (canContinueViaRevision.value && selected.value.can_revise === true) {
    return '已核实本次分配未成功，已恢复修改并重新报价入口。';
  }
  return '已核实本次分配未成功，原单不满足续办条件，仅保留只读核对结果。';
});
const batchBody = computed(() => {
  if (!canAllocate.value || !batchPeople.value.length) return;
  const row = selected.value;
  const scope = row.allocation_scope;
  return {
    text: '分配已付席位', purpose: row.snapshot.procurement.purpose,
    department_id: row.snapshot.procurement.department_id, expected_total_cents: 0,
    allocation_order_id: scope.order_id, payment_proof: row.revision_scope.payment_proof,
    lines: [{ item_id: scope.item_id, reuse_order_id: scope.order_id,
      quantity: batchPeople.value.length, assignee_ids: [...batchPeople.value] }],
  };
});
const liveBatchFacts = computed(() => JSON.stringify([
  policy.value?.threshold_cents, policy.value?.policy_version,
  batchPeople.value.map(id => people.value.find(p => p.id === id)),
]));
watch(liveBatchFacts, () => { batchReview.value = undefined; });
const batchSignature = computed(() => {
  const row = selected.value;
  const routing = row?.snapshot?.procurement;
  return JSON.stringify([row?.id, batchBody.value, row?.allocation_scope,
    routing?.high_amount, routing?.approval_total_cents, routing?.threshold_cents, routing?.policy_version,
    liveBatchFacts.value]);
});
watch(() => selected.value?.id, () => { batchPeople.value = []; batchReview.value = undefined; });
function clientRefusal(e: unknown): e is ApiError {
  return e instanceof ApiError && e.status >= 400 && e.status < 500 && ![408, 429].includes(e.status);
}
function preWriteSubmissionRefusal(e: unknown) {
  return clientRefusal(e) && (e.status === 422 || PRE_WRITE_REFUSAL_CODES.has(e.code || ''));
}
function forgetAttempt(attempt: Attempt) {
  attempts.value = attempts.value.filter(a => a.key !== attempt.key);
  saveAttempts();
}
async function batchRejected(e: unknown, root: string, ticket: number) {
  if (!clientRefusal(e)) throw e;
  const message = allocationMessages[e.code || ''];
  if (ticket !== generation || selected.value?.id !== root) return;
  batchReview.value = undefined;
  if (e.status === 409) await open(root);
  if (ticket === generation && selected.value?.id === root) error.value = message || e.message;
}
async function reviewBatch() {
  const body = batchBody.value;
  if (!body) return;
  const root = selected.value.id;
  const signature = batchSignature.value;
  const ticket = generation;
  batchReview.value = undefined;
  try {
    const review = await props.api(`/v1/procurement/requests/${root}/allocation-preview`, post(body));
    if (ticket !== generation || signature !== batchSignature.value) return;
    if (review.remaining_payable_cents !== 0) throw new Error('本批新增应付不为零，不能分配。');
    if (!/^[0-9a-f]{64}$/.test(review.allocation_review || '')) throw new Error('本批核对凭证缺失，请重新核对。');
    batchReview.value = { signature, token: review.allocation_review, amount: review.approval_total_cents, payable: review.remaining_payable_cents, finance: review.high_amount };
  } catch (e) { await batchRejected(e, root, ticket); }
}
const stoppedBatchLabels: Record<string, string> = {
  rejected: '已拒绝', cancelled: '已取消', expired: '已过期', blocked: '受阻',
};
async function showStoppedBatch(attempt: Attempt, status: string, root: string) {
  forgetAttempt(attempt);
  batchReview.value = undefined;
  batchPeople.value = [];
  notice.value = `原批次${stoppedBatchLabels[status]}，请重新核对并确认新一批分配。`;
  await open(root);
}
function isStoppedBatch(status: string) {
  return Object.hasOwn(stoppedBatchLabels, status);
}
async function submitBatch() {
  const root = selected.value.id;
  if (!batchBody.value || batchReview.value?.signature !== batchSignature.value) return;
  const ticket = generation;
  const path = `/v1/procurement/requests/${root}/revise`;
  // The original is available again: known results belong to a previous allocation cycle.
  attempts.value = attempts.value.filter(a => !(a.path === path && a.resultId));
  const body = { ...batchBody.value, allocation_review: batchReview.value!.token };
  const attempt = attemptFor(path, body);
  batchReview.value = undefined;
  let batch;
  try { batch = await sendAttempt(attempt, body); }
  catch (e) { await batchRejected(e, root, ticket); return; }
  if (!batch || selected.value?.id !== root) return;
  if (isStoppedBatch(batch.status)) return showStoppedBatch(attempt, batch.status, root);
  batchPeople.value = [];
  notice.value = `本批已提交审批：${batch.id}。`;
  await refresh();
}
const correction = ref<any>(props.conversationId ? null : props.correction ?? null);
const cancellationReason = ref("");
let cancellationAttempt: { body: string; key: string } | null = null;
let decisionAttempt: { body: string; key: string } | null = null;
let generation = 0;
let refreshGeneration = 0;
let detailGeneration = 0;
let ledgerGeneration = 0;
const thresholdError = ref('');
const mode = computed(() => props.mode || 'procurement');
const entryLabels: Record<string, string> = { opening: '期初入账', purchase: '采购付款', refund: '采购退款' };
let polling = false;
let timer: ReturnType<typeof setInterval> | undefined;
type Attempt = {
  signature?: string;
  fingerprint?: string;
  key: string;
  path: string;
  body?: any;
  resultId?: string;
  uncertain?: boolean;
  correctionId?: string;
};
// FIPS 180-4 SHA-256. Fingerprint UTF-8 bytes synchronously before choosing a business key.
function sha256Hex(input: string): string {
  const k = [
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
  ];
  const state = new Uint32Array([0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
    0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19]);
  const bytes = new TextEncoder().encode(input);
  const padded = new Uint8Array(Math.ceil((bytes.length + 9) / 64) * 64);
  padded.set(bytes);
  padded[bytes.length] = 0x80;
  const view = new DataView(padded.buffer);
  view.setUint32(padded.length - 8, Math.floor(bytes.length / 0x20000000));
  view.setUint32(padded.length - 4, bytes.length * 8);
  const rotr = (x: number, n: number) => (x >>> n) | (x << (32 - n));
  const w = new Uint32Array(64);
  for (let offset = 0; offset < padded.length; offset += 64) {
    let [a, b, c, d, e, f, g, h] = state;
    for (let i = 0; i < 64; i++) {
      if (i < 16) w[i] = view.getUint32(offset + i * 4);
      else {
        const x = w[i - 15], y = w[i - 2];
        w[i] = w[i - 16] + (rotr(x, 7) ^ rotr(x, 18) ^ (x >>> 3)) + w[i - 7]
          + (rotr(y, 17) ^ rotr(y, 19) ^ (y >>> 10));
      }
      const t1 = h + (rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25)) + ((e & f) ^ (~e & g)) + k[i] + w[i];
      const t2 = (rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22)) + ((a & b) ^ (a & c) ^ (b & c));
      h = g; g = f; f = e; e = (d + t1) >>> 0;
      d = c; c = b; b = a; a = (t1 + t2) >>> 0;
    }
    [a, b, c, d, e, f, g, h].forEach((v, i) => { state[i] += v; });
  }
  return Array.from(state, v => v.toString(16).padStart(8, '0')).join('');
}
const attempts = ref<Attempt[]>([]);
const attemptStorage = () =>
  `caseflow:p7:attempt:${props.identity?.tenant}:${props.identity?.id}`;
function saveAttempts() {
  sessionStorage.setItem(
    attemptStorage(),
    JSON.stringify(
      attempts.value.map(({ key, path, resultId, correctionId, fingerprint, uncertain }) => ({
        key, path, resultId, correctionId, fingerprint, uncertain,
      })),
    ),
  );
}
function readAttempts() {
  try {
    const stored = JSON.parse(sessionStorage.getItem(attemptStorage()) || "[]");
    // Preserve the old single-slot attempt, including its original business key.
    const prior = Array.isArray(stored)
      ? stored
      : stored?.signature
        ? [{ ...JSON.parse(stored.signature), ...stored }]
        : [];
    attempts.value = prior
      .filter(
        (a: any) => typeof a.key === "string" && typeof a.path === "string",
      )
      .map(({ key, path, resultId, correctionId, fingerprint }: Attempt) => ({
        key, path, resultId, correctionId,
        fingerprint: typeof fingerprint === 'string' && /^[0-9a-f]{64}$/.test(fingerprint) ? fingerprint : undefined,
        uncertain: resultId ? undefined : true,
      }));
    saveAttempts();
  } catch {
    attempts.value = [];
  }
}
const post = (value: unknown): RequestInit => ({
  method: "POST",
  headers: { "Content-Type": "application/json" },
  body: JSON.stringify(value),
});
function editedDemand() {
  const { assignment_intent, budget_cents } = workspaceState.value!.draft!;
  return {
    assignment_intent,
    budget_cents,
    purpose: purpose.value,
    lines: lines.value.map(({ item_id, quantity, assignee_ids, reuse }) => ({
      item_id, quantity, assignee_ids: [...assignee_ids], ...(reuse ? { reuse } : {}),
    })),
  };
}
watch(
  () => workspaceState.value?.draft ? JSON.stringify(editedDemand()) : "",
  (value) => {
    if (workspaceQuoteSignature.value && workspaceQuoteSignature.value !== value) {
      workspaceQuoteSignature.value = "";
      structuredQuote.value = undefined;
    }
  },
  { flush: "sync" },
);
async function saveAndReturn() {
  const ticket = generation;
  const state = workspaceState.value;
  const path = workspacePath.value;
  if (!path || !state?.draft || state.request_ref || workspaceWriteFenced.value) return;
  await props.api(path, {
    ...post({ expected_version: state.version, draft: editedDemand() }),
    method: "PUT",
  });
  if (ticket === generation) returnToConversation();
}
const total = computed(() =>
  structuredWorkspaceEdit.value && structuredQuote.value
    ? structuredQuote.value.total_cents
    : editingLines.value.reduce((sum, line) => sum + (line.quote?.total_cents || 0), 0),
);
const confirmed = computed(() =>
  structuredWorkspaceEdit.value && structuredQuote.value ? workspaceQuoteSignature.value !== "" : editingLines.value.every(
    (line) =>
      line.quote &&
      line.quote.item_id === line.item_id &&
      line.quote.quantity === line.quantity,
  ),
);
const gateNames: Record<string, string> = {
  procurement: "主管业务确认",
  finance: "独立财务批准",
};
const localTime = (date: string) =>
  new Date(date).toLocaleString("zh-CN", {
    timeZone: "Asia/Shanghai",
    hour12: false,
  });
function attemptFor(path: string, body: unknown) {
  const signature = JSON.stringify({
    path,
    body,
    correctionId: correction.value?.id,
  });
  const fingerprint = sha256Hex(signature);
  let saved = attempts.value.find(a => a.signature === signature ||
    (!!a.fingerprint && a.fingerprint === fingerprint && a.path === path && a.correctionId === correction.value?.id));
  if (!saved) {
    const unresolved = attempts.value.find(
      (a) => (!a.body || a.uncertain) && !a.resultId && a.path === path,
    );
    if (unresolved)
      throw new Error(
        "此业务仍有待恢复的原提交，请先按原业务键查询结果。不能换键重复办理。",
      );
    saved = {
      signature, fingerprint,
      key: crypto.randomUUID(),
      path,
      body,
      correctionId: correction.value?.id,
    };
    attempts.value.push(saved);
    saveAttempts();
  }
  return saved;
}
async function sendAttempt(attempt: Attempt, postBody = attempt.body) {
  const ticket = generation;
  const result =
    postBody === undefined
      ? await props.api(
          `/v1/procurement/attempts/${encodeURIComponent(attempt.key)}${attempt.correctionId ? "?correction_id=" + encodeURIComponent(attempt.correctionId) : ""}`,
        )
      : await props.api(attempt.path, {
          ...post(postBody),
          headers: {
            "Content-Type": "application/json",
            "Idempotency-Key": attempt.key,
            ...(attempt.correctionId
              ? { "Correction-Id": attempt.correctionId }
              : {}),
          },
        }).catch((e: unknown) => {
          if (ticket === generation) {
            if (!attempt.uncertain && preWriteSubmissionRefusal(e)) forgetAttempt(attempt);
            else {
              attempt.uncertain = true;
              saveAttempts();
            }
          }
          throw e;
        });
  if (ticket !== generation) return null;
  attempt.resultId = result.id;
  attempt.uncertain = undefined;
  saveAttempts();
  return result;
}
async function recoverAttempt(attempt: Attempt) {
  // A lookup never resends a buffered form. Explicit confirmation supplies its own body.
  delete attempt.body;
  const result = await sendAttempt(attempt);
  if (!result) return;
  if (isStoppedBatch(result.status) && result.snapshot?.procurement?.allocation_order_id) {
    const root = /^\/v1\/procurement\/requests\/([^/]+)\/revise$/.exec(attempt.path)?.[1];
    if (root) return showStoppedBatch(attempt, result.status, root);
  }
  if (result.status === "manual_review_required") {
    correction.value = null;
    notice.value = `已恢复原人工审核 ${result.id}，负责人 ${result.owner_id}；未确认退款。`;
  } else {
    await open(result.id);
    notice.value = "已恢复原办理记录，显示服务器当前状态。";
    await refresh();
  }
}
async function act(action: () => Promise<void>, allowDuringCheck = false) {
  // Request navigation can overlap verification, but does not own the busy flag.
  const concurrentRead = busy.value && allowDuringCheck && allocationCheckGeneration.value === generation;
  if (busy.value && !concurrentRead) return;
  let ticket = generation;
  let detailTicket = detailGeneration;
  if (!concurrentRead) busy.value = true;
  error.value = "";
  notice.value = "";
  try {
    const pending = action();
    ticket = generation;
    detailTicket = detailGeneration;
    await pending;
  } catch (e) {
    if (ticket === generation && (!concurrentRead || detailTicket === detailGeneration)) {
      if (!concurrentRead && workspacePath.value && !revisedFrom.value && e instanceof ApiError) {
        if (e.status === 409 && !(action === getQuotes && e.code === "procurement_insufficient_available_seats")) {
          workspaceWriteFenced.value = true;
          workspaceRetryAvailable.value = false;
        }
        if ([409, 503].includes(e.status)) workspaceQuoteSignature.value = "";
        if ([401, 403, 404, 410].includes(e.status)) {
          workspaceState.value = undefined;
          workspaceQuoteSignature.value = "";
          workspaceRetryAvailable.value = false;
        }
      }
      error.value = e instanceof Error ? e.message : "采购操作失败";
    }
  } finally {
    if (ticket === generation && !concurrentRead) busy.value = false;
  }
}
async function loadLedger(append = false) {
  if (!caps.value.can_read_account) return;
  account.value = null;
  const ticket = generation;
  const ledgerTicket = ++ledgerGeneration;
  const page = await props.api(
    `/v1/procurement/ledger?limit=20&after_id=${append ? nextAfter.value || 0 : 0}`,
  );
  if (ticket !== generation || ledgerTicket !== ledgerGeneration || !caps.value.can_read_account) return;
  entries.value = append ? [...entries.value, ...page.items] : page.items;
  nextAfter.value = page.next_after_id;
  account.value = null;
  try {
    const current = await props.api("/v1/procurement/account");
    if (ticket === generation && ledgerTicket === ledgerGeneration && caps.value.can_read_account) account.value = current;
  } catch (e) {
    if (ticket === generation) account.value = null;
    throw e;
  }
}
async function reconcilePostCheckAuthFailure(e: ApiError, root: string, isCurrent: () => boolean, clearAddressedDetail: () => void) {
  if (!isCurrent()) return;
  if (e.status === 404 || e.status === 403) {
    ++refreshGeneration;
    // A missing allocation batch does not imply that the root request is unreadable.
    await Promise.allSettled([
      props.api(`/v1/approval-requests/${root}`).then(detail => {
        if (isCurrent() && selected.value?.id === root) selected.value = detail;
      }, failure => {
        if (failure instanceof ApiError && [403, 404].includes(failure.status)) clearAddressedDetail();
      }),
      props.api('/v1/procurement/capabilities').then(permissions => {
        if (!isCurrent()) return;
        caps.value = permissions;
        if (!permissions.can_read_account) {
          account.value = null;
          entries.value = [];
          nextAfter.value = null;
        }
      }, failure => {
        if (!isCurrent() || !(failure instanceof ApiError) || failure.status !== 403) return;
        caps.value = {};
        licenses.value = [];
        account.value = null;
        entries.value = [];
        nextAfter.value = null;
        requests.value = [];
        clearAddressedDetail();
      }),
    ]);
    if (isCurrent()) {
      await Promise.allSettled([
        props.api('/v1/procurement/requests').then(listing => {
          if (isCurrent()) requests.value = listing.items;
        }, failure => {
          if (isCurrent() && failure instanceof ApiError && failure.status === 403) requests.value = [];
        }),
        (caps.value.can_create ? props.api('/v1/procurement/available-licenses') : Promise.resolve({ items: [] })).then(available => {
          if (isCurrent()) licenses.value = available.items;
        }, () => {
          if (isCurrent()) licenses.value = [];
        }),
      ]);
    }
  }
}
async function checkAllocation() {
  const root = selected.value?.id;
  if (!root || !selectedHasPendingVerification.value || !canCheckAllocation.value) return;
  const ticket = generation;
  let detailTicket = detailGeneration;
  let cleared = false;
  const isCurrent = () => ticket === generation && detailTicket === detailGeneration && (selected.value?.id === root || (cleared && !selected.value));
  const clearAddressedDetail = () => {
    if (!isCurrent()) return;
    clearSelected();
    requests.value = requests.value.filter(r => r.id !== root);
    notice.value = "";
    detailTicket = detailGeneration;
    cleared = true;
  };
  allocationCheckGeneration.value = ticket;
  try {
    const { verification, ...detail } = await props.api(`/v1/procurement/requests/${root}/allocation-check`, { method: 'POST' });
    if (!isCurrent()) return;
    // Invalidate any detail read that started before the verification settled.
    detailTicket = ++detailGeneration;
    selected.value = detail;
    switch (verification?.outcome) {
      case 'verified_delivered':
        notice.value = '已核实交付成功，该接收人的席位已转为已交付。';
        break;
      case 'verified_not_committed':
        notice.value = { notCommittedRequestId: root };
        break;
      case 'no_pending_verification':
        notice.value = '当前无待核对席位，已刷新最新状态。';
        break;
    }
    try {
      await refresh(false, true);
    } catch (e) {
      if (isCurrent() && e instanceof ApiError && [403, 404].includes(e.status)) {
        await reconcilePostCheckAuthFailure(e, root, isCurrent, clearAddressedDetail);
      }
      // Transient refresh failures do not change the settled outcome.
    }
  } catch (e) {
    if (!isCurrent()) return;
    if (e instanceof ApiError) {
      if ((e.status === 403 || e.status === 404) && selected.value?.id === root) {
        selected.value = { ...selected.value, can_check_allocation: false };
      }
      error.value = allocationMessages[e.code || ''] || e.message;
      await reconcilePostCheckAuthFailure(e, root, isCurrent, clearAddressedDetail);
    } else {
      error.value = e instanceof Error ? e.message : '核对分配结果失败。';
    }
  } finally {
    if (allocationCheckGeneration.value === ticket) allocationCheckGeneration.value = undefined;
  }
}
async function checkLateReceipts() {
  const root = selected.value?.id;
  if (!root || !canCheckLateReceipts.value) return;
  const ticket = generation;
  let detailTicket = detailGeneration;
  const isCurrent = () => ticket === generation && detailTicket === detailGeneration && selected.value?.id === root;
  try {
    const { late_receipt_result, ...detail } = await props.api(
      `/v1/procurement/requests/${encodeURIComponent(root)}/late-receipts`, { method: 'POST' },
    );
    if (!isCurrent()) return;
    // Do not let a detail or list read started before the check overwrite the result.
    detailTicket = ++detailGeneration;
    selected.value = detail;
    notice.value = late_receipt_result?.recorded
      ? '已核对并补记匹配回执。'
      : late_receipt_result?.duplicate
        ? '已确认此前补记结果，未重复计数。'
        : '暂未发现匹配的可补记回执，结案快照未改变。';
    await refresh(false, true);
  } catch (e) {
    if (isCurrent()) throw e;
  }
}
async function submitManualClosure() {
  const ticket = generation;
  const root = selected.value?.id;
  const detailTicket = detailGeneration;
  const detail = await closeManually();
  if (!detail || ticket !== generation || detailTicket !== detailGeneration || selected.value?.id !== root) return;
  ++detailGeneration;
  ++refreshGeneration;
  selected.value = detail;
  requests.value = requests.value.map(row => row.id === root
    ? { ...row, manual_closure: detail.manual_closure, business: detail.business }
    : row);
  try {
    await refresh(false, true);
  } catch (e) {
    const isCurrent = () => ticket === generation && detailTicket + 1 === detailGeneration && selected.value?.id === root;
    if (!root || !isCurrent()) return;
    if (e instanceof ApiError && [403, 404].includes(e.status)) {
      await reconcilePostCheckAuthFailure(e, root, isCurrent, () => {
        clearSelected();
        requests.value = requests.value.filter(row => row.id !== root);
      });
    }
    if (isCurrent()) error.value = '人工结案已记录，但最新列表或详情暂不可读取。';
  }
}
function clearSelected() {
  ++detailGeneration;
  selected.value = null;
  batchPeople.value = [];
  batchReview.value = undefined;
  manualReviews.value = [];
}
async function refresh(initialize = false, includeLicenses = false) {
  const ticket = generation;
  const refreshTicket = ++refreshGeneration;
  const isCurrent = () => ticket === generation && refreshTicket === refreshGeneration;
  const permissions = await props.api("/v1/procurement/capabilities");
  if (ticket !== generation || refreshTicket !== refreshGeneration) return;
  const revoked = caps.value.can_read_account && !permissions.can_read_account;
  caps.value = permissions;
  if (!permissions.can_read_account) {
    account.value = null;
    entries.value = [];
    nextAfter.value = null;
  }
  if (revoked) {
    generation++;
    busy.value = false;
  }
  if (mode.value !== 'procurement') return;
  const [listing, directory, currentPolicy] = await Promise.all([
    props.api("/v1/procurement/requests"),
    props.api("/v1/procurement/people", { headers: { 'Include-Mapping-Version': 'true' } }),
    props.api("/v1/procurement/threshold"),
  ]);
  if (ticket !== generation || refreshTicket !== refreshGeneration) return;
  requests.value = listing.items;
  people.value = directory.items;
  policy.value = currentPolicy;
  if (includeLicenses) {
    try {
      const available = permissions.can_create ? await props.api("/v1/procurement/available-licenses") : { items: [] };
      if (isCurrent()) licenses.value = available.items;
    } catch (e) {
      if (!isCurrent()) return;
      if (!(e instanceof ApiError) || e.status !== 403) throw e;
      licenses.value = [];
    }
  }
  if (!isCurrent()) return;
  if (initialize) {
    department.value = directory.department_id;
    thresholdYuan.value = centsToYuan(currentPolicy.threshold_cents);
  }
  if (selected.value) {
    const id = selected.value.id;
    const detailTicket = detailGeneration;
    try {
      const detail = await props.api(`/v1/approval-requests/${id}`);
      if (isCurrent() && detailTicket === detailGeneration && selected.value?.id === id)
        selected.value = detail;
    } catch (e) {
      if (!isCurrent() || detailTicket !== detailGeneration || selected.value?.id !== id) return;
      throw e;
    }
  }
}
async function load() {
  const ticket = ++generation;
  workspaceState.value = undefined;
  workspaceQuoteSignature.value = "";
  structuredQuote.value = undefined;
  workspaceWriteFenced.value = Boolean(workspacePath.value);
  workspaceRetryAvailable.value = false;
  workspaceAttempt = undefined;
  workspaceStorageBlocked = false;
  selected.value = null;
  account.value = null;
  policy.value = null;
  entries.value = [];
  requests.value = [];
  items.value = [];
  people.value = [];
  caps.value = {};
  licenses.value = [];
  manualReviews.value = [];
  attempts.value = [];
  const permissions = await props.api("/v1/procurement/capabilities");
  if (ticket !== generation) return;
  caps.value = permissions;
  if (mode.value === 'ledger') {
    if (permissions.can_read_account) await loadLedger();
    return;
  }
  if (mode.value === 'rules') {
    if (!permissions.can_manage_threshold) return;
    const current = await props.api('/v1/procurement/threshold');
    if (ticket !== generation) return;
    policy.value = current;
    thresholdYuan.value = centsToYuan(policy.value.threshold_cents);
    return;
  }
  if (permissions.can_create) {
    if (workspacePath.value) await restoreWorkspaceAttempt(ticket);
    if (ticket !== generation) return;
    readAttempts();
  }
  const reads = await Promise.allSettled([
    props.api("/v1/procurement/catalog").then((v) => {
      if (ticket === generation) items.value = v.items;
    }),
    ...(permissions.can_create
      ? [
          props.api("/v1/procurement/available-licenses").then((v) => {
            if (ticket === generation) licenses.value = v.items;
          }),
        ]
      : []),
    refresh(true),
    ...(permissions.can_prepare_onboarding_demand
      ? [
          props.api("/v1/onboarding/personnel").then((v) => {
            if (ticket === generation)
              onboardingPeople.value = v.items.filter(
                (p: any) => p.status === "confirmed",
              );
          }),
        ]
      : []),
  ]);
  const failure = reads.find(
    (v): v is PromiseRejectedResult => v.status === "rejected",
  );
  if (failure && ticket === generation)
    error.value = String(failure.reason?.message || failure.reason);
  if (ticket === generation && !workspacePath.value && correction.value)
    await resumeCorrection(correction.value);
  if (ticket === generation && workspacePath.value && permissions.can_create && !failure &&
      !workspaceWriteFenced.value && !workspaceState.value) {
    const state: ProcurementWorkspaceState = await props.api(workspacePath.value);
    if (ticket !== generation) return;
    await showWorkspaceState(state);
  }
}
async function showWorkspaceState(state: NonNullable<typeof workspaceState.value>) {
  workspaceState.value = state;
  if (state.request_ref) await open(state.request_ref.id);
  else if (state.draft) {
    lines.value = state.draft.lines.map((line) => ({ ...line, quote: null }));
    purpose.value = state.draft.purpose;
  }
}
async function restoreWorkspaceAttempt(ticket: number) {
  const slot = workspaceSlot.value;
  if (!slot) {
    error.value = "无法确认原提交所属的身份和会话，已暂停提交。";
    return;
  }
  try {
    workspaceAttempt = readWorkspaceAttempt(slot);
  } catch (e) {
    workspaceStorageBlocked = true;
    error.value = e instanceof Error ? e.message : "无法读取原提交记录。";
    return;
  }
  workspaceWriteFenced.value = !!workspaceAttempt;
  if (!workspaceAttempt) return;
  try {
    await lookupWorkspaceAttempt(workspaceAttempt, ticket, slot);
  } catch (e) {
    if (currentWorkspaceAttempt(ticket, slot))
      error.value = e instanceof Error ? e.message : "无法核对原提交。";
  }
}
async function reloadWorkspace() {
  const ticket = generation;
  const path = workspacePath.value;
  if (!path) return;
  const slot = workspaceSlot.value;
  if (!slot || !caps.value.can_create || workspaceStorageBlocked) {
    await load();
    return;
  }
  if (workspaceAttempt) {
    await lookupWorkspaceAttempt(workspaceAttempt, ticket, slot);
    return;
  }
  const state = await props.api(path);
  if (!currentWorkspaceAttempt(ticket, slot)) return;
  workspaceWriteFenced.value = false;
  workspaceRetryAvailable.value = false;
  workspaceQuoteSignature.value = "";
  structuredQuote.value = undefined;
  await showWorkspaceState(state);
}
async function resumeCorrection(entry: any) {
  const ticket = generation;
  correction.value = entry;
  revisedFrom.value = null;
  if (entry.business_type === "refund") {
    const source = await props.api(`/v1/approval-requests/${entry.source_id}`);
    if (ticket !== generation) return;
    const parent = source.procurement_relations?.find(
      (r: any) => r.direction === "parent" && r.kind === "refund",
    );
    if (!parent) throw new Error("原付款关联不可读取，请由财务核对原收据。");
    await open(parent.id);
    if (ticket !== generation) return;
    const refund = source.snapshot.procurement.refund;
    if (!refundableOrders.value.includes(refund.order_id)) {
      refundOrder.value = "";
      throw new Error("此原订单当前不可申请退款。");
    }
    refundOrder.value = refund.order_id;
    refundAmount.value = refund.amount_cents;
    refundReason.value = "";
    notice.value = `退款补正：${entry.reason}。请重新确认原订单、金额并填写理由；需重新两级审批。`;
  } else {
    await open(entry.source_id);
    if (ticket !== generation) return;
    revise();
    notice.value =
      "请重新选择商品、获取报价并确认补正版本；原订单仍保留，已付款商品必须引用原许可。";
  }
}
async function getQuotes() {
  const ticket = generation;
  if (workspacePath.value && !revisedFrom.value) {
    if (!editableWorkspace.value || !workspaceState.value || workspaceWriteFenced.value) return;
    workspaceQuoteSignature.value = "";
    structuredQuote.value = undefined;
    for (const line of lines.value) line.quote = null;
    const path = workspacePath.value;
    const version = workspaceState.value.version;
    const draft = editedDemand();
    const signature = JSON.stringify(draft);
    const isCurrent = () => ticket === generation && path === workspacePath.value &&
      version === workspaceState.value?.version && !workspaceWriteFenced.value && !revisedFrom.value &&
      signature === JSON.stringify(editedDemand());
    let quote;
    try {
      quote = await props.api(path + "/quote", post({ expected_version: version, draft }));
    } catch (e) {
      if (isCurrent()) throw e;
      return;
    }
    if (!isCurrent()) return;
    if (structuredWorkspaceEdit.value && (draft.lines.length > 1 || draft.lines[0].reuse)) {
      const reviewed: StructuredQuote = quote;
      if (!reviewed.allocation_digest || reviewed.lines?.length !== draft.lines.length ||
          reviewed.lines.some((row, index) => row.item_id !== draft.lines[index].item_id ||
            row.quantity !== draft.lines[index].quantity || row.reuse + row.purchase !== row.quantity ||
            (row.purchase > 0) !== Boolean(row.quote?.quote))) {
        throw new Error("逐行报价与当前草稿不一致，请重新报价。");
      }
      structuredQuote.value = reviewed;
      reviewed.lines.forEach((row, index) => { lines.value[index].quote = row.quote; });
    } else {
      lines.value[0].quote = quote;
    }
    workspaceQuoteSignature.value = signature;
    notice.value = workspaceReady.value ? "请核对席位、分配意图和整单应付。" : "新增应付已超过本次预算上限。";
    return;
  }
  const available = await props.api("/v1/procurement/available-licenses");
  if (ticket !== generation) return;
  licenses.value = available.items;
  for (const line of editingLines.value) {
    if (line.reuse_order_id) {
      const available = licenses.value.find(
        (l) => l.order_id === line.reuse_order_id && l.item_id === line.item_id,
      );
      if (!available || available.available < line.quantity)
        throw new Error("原许可不可分配，请刷新服务器库存");
      line.quote = {
        item_id: line.item_id,
        quantity: line.quantity,
        total_cents: 0,
        quote_id: `复用 ${available.order_id}`,
        catalog_version: "原已购许可",
        valid_until: available.valid_until,
      };
    } else {
      const quote = await props.api(
        "/v1/procurement/quote",
        post({ item_id: line.item_id, quantity: line.quantity }),
      );
      if (ticket !== generation) return;
      line.quote = quote;
    }
  }
  notice.value = "请确认商品、版本、数量、使用人、有效期和整单金额。";
}
async function submit() {
  if (workspacePath.value && !revisedFrom.value) {
    if (!workspaceReady.value || !workspaceState.value || !confirmed.value) return;
    const body: WorkspaceSubmitAttempt["body"] = {
      expected_version: workspaceState.value.version,
      draft: editedDemand(),
      expected_total_cents: total.value,
      ...(structuredQuote.value ? {
        quotes: structuredQuote.value.lines.map((line) => line.quote?.quote ?? null),
        allocation_digest: structuredQuote.value.allocation_digest,
      } : { quote: editingLines.value[0].quote.quote }),
      exception_reason: editingExceptionReason.value || null,
    };
    await sendWorkspaceAttempt({ key: crypto.randomUUID(), body }, false);
    return;
  }
  if (correction.value?.business_type === "refund")
    throw new Error("当前是退款补正，请使用原订单退款表单。");
  if (!confirmed.value) throw new Error("请先获取并确认当前商品和数量的报价");
  const body = {
    text: "软件采购",
    ...(revisedFrom.value && reviewedScope.value?.payment_proof ? { payment_proof: reviewedScope.value.payment_proof } : {}),
    purpose: editingPurpose.value,
    department_id: editingDepartment.value,
    ...(onboardingIds.value.length
      ? { onboarding_person_ids: onboardingIds.value }
      : {}),
    expected_total_cents: total.value,
    ...(editingExceptionReason.value
      ? { exception_reason: editingExceptionReason.value }
      : {}),
    lines: editingLines.value.map((l) => ({
      item_id: l.item_id,
      quantity: l.quantity,
      ...(l.reuse_order_id
        ? { reuse_order_id: l.reuse_order_id }
        : { quote: l.quote.quote }),
      assignee_ids: l.assignee_ids,
    })),
  };
  const path = revisedFrom.value
    ? `/v1/procurement/requests/${revisedFrom.value}/revise`
    : "/v1/procurement/requests";
  const attempt = attemptFor(path, body);
  const parent = revisedFrom.value;
  const ticket = generation;
  let result;
  try {
    result = await sendAttempt(attempt, body);
  } catch (e) {
    if (ticket !== generation) return;
    const code = e instanceof ApiError ? (e.code || e.message) : "";
    if (!parent || !(e instanceof ApiError) || e.status !== 409 || ![
      "procurement_revision_target_exceeds_paid_license", "procurement_paid_item_requires_original_license_reuse", "procurement_payment_changed",
    ].includes(code)) throw e;
    for (const line of revisionLines.value) line.quote = null;
    error.value = code === "procurement_revision_target_exceeds_paid_license"
      ? "修订未提交：目标席位数超过原单已付许可数量，原单不支持为同一商品补买差额。"
      : "修订未提交：原单已付款，请核对已付许可并重新确认。";
    await open(parent);
    if (ticket !== generation || selected.value?.id !== parent) return;
    reviewedScope.value = selected.value.revision_scope;
    for (const line of revisionLines.value) {
      const paid = selected.value.revision_scope?.orders?.find((o: {item_id: string}) => o.item_id === line.item_id);
      if (paid) line.reuse_order_id = paid.order_id;
    }
    return;
  }
  if (!result) return;
  selected.value = result;
  correction.value = null;
  revisedFrom.value = null;
  notice.value = "已提交，审批完成后后台自动付款并交付。";
  await refresh();
}
function currentWorkspaceAttempt(ticket: number, slot: string) {
  return ticket === generation && slot === workspaceSlot.value;
}
function workspaceSubmitInit(attempt: WorkspaceSubmitAttempt) {
  return {
    ...post(attempt.body),
    headers: { "Content-Type": "application/json", "Idempotency-Key": attempt.key },
  };
}
function forgetWorkspaceAttempt(slot: string, attempt: WorkspaceSubmitAttempt) {
  clearWorkspaceAttempt(slot, attempt);
  workspaceAttempt = undefined;
  workspaceWriteFenced.value = false;
  workspaceRetryAvailable.value = false;
}
function hasWorkspaceRequest(state: ProcurementWorkspaceState | null | undefined): state is ProcurementWorkspaceState {
  return state?.request_ref?.kind === "approval" &&
    typeof state.request_ref.id === "string" && !!state.request_ref.id.trim();
}
async function receiveWorkspaceSubmit(state: ProcurementWorkspaceState, slot: string, attempt: WorkspaceSubmitAttempt) {
  // Display the verified original even if the browser temporarily fails to clear the slot.
  try {
    forgetWorkspaceAttempt(slot, attempt);
  } finally {
    await showWorkspaceState(state);
  }
}
async function lookupWorkspaceAttempt(attempt: WorkspaceSubmitAttempt, ticket: number, slot: string) {
  const path = workspacePath.value;
  if (!path || !currentWorkspaceAttempt(ticket, slot) || !caps.value.can_create) return;
  workspaceRetryAvailable.value = false;
  let state: ProcurementWorkspaceState;
  try {
    state = await props.api(path + "/submit/lookup", workspaceSubmitInit(attempt));
  } catch (e) {
    if (!currentWorkspaceAttempt(ticket, slot)) return;
    if (e instanceof ApiError && e.status === 404 &&
        e.code === "assistant_procurement_workspace_submit_not_committed" && !workspaceState.value?.request_ref) {
      workspaceRetryAvailable.value = true;
      notice.value = "尚未查到原提交，可重试原请求。";
      return;
    }
    throw e;
  }
  if (!currentWorkspaceAttempt(ticket, slot)) return;
  if (!hasWorkspaceRequest(state)) throw new Error("未收到已提交申请编号，请核对原提交。");
  await receiveWorkspaceSubmit(state, slot, attempt);
}
// Explicit 409 refusals before creation; only the first send can use these to discard its attempt.
const WORKSPACE_PRE_WRITE_REFUSALS = new Set([
  "assistant_procurement_over_budget",
  "assistant_procurement_draft_or_inventory_changed",
  "procurement_lead_exception_explanation_required",
  "procurement_quote_changed_or_expired",
  "procurement_seat_capacity_insufficient",
]);
async function sendWorkspaceAttempt(attempt: WorkspaceSubmitAttempt, retry: boolean) {
  const ticket = generation;
  const slot = workspaceSlot.value;
  const path = workspacePath.value;
  if (!slot || !path || !caps.value.can_create) return;
  workspaceWriteFenced.value = true;
  workspaceRetryAvailable.value = false;
  workspaceQuoteSignature.value = "";
  try {
    persistWorkspaceAttempt(slot, attempt, retry);
  } catch (e) {
    workspaceStorageBlocked = true;
    throw new Error("无法保存原提交记录，未发送请求。", { cause: e });
  }
  workspaceAttempt = attempt;
  let state: ProcurementWorkspaceState | undefined;
  try {
    state = await props.api(path + "/submit", workspaceSubmitInit(attempt));
  } catch (e) {
    if (!currentWorkspaceAttempt(ticket, slot)) return;
    if (e instanceof ApiError && e.status >= 400 && e.status < 500 && e.status !== 408) {
      if (!retry && e.status === 409 && WORKSPACE_PRE_WRITE_REFUSALS.has(e.code ?? "")) {
        forgetWorkspaceAttempt(slot, attempt);
        structuredQuote.value = undefined;
        for (const line of lines.value) line.quote = null;
        error.value = e.message;
        return;
      }
      throw e;
    }
  }
  if (!currentWorkspaceAttempt(ticket, slot)) return;
  if (hasWorkspaceRequest(state)) await receiveWorkspaceSubmit(state, slot, attempt);
  else await lookupWorkspaceAttempt(attempt, ticket, slot);
}
async function retryWorkspaceAttempt() {
  if (workspaceRetryAvailable.value && workspaceAttempt) await sendWorkspaceAttempt(workspaceAttempt, true);
}
async function open(id: string) {
  const ticket = generation;
  const detailTicket = ++detailGeneration;
  selected.value = null;
  manualReviews.value = [];
  try {
    const detail = await props.api(`/v1/approval-requests/${id}`);
    if (ticket !== generation || detailTicket !== detailGeneration) return;
    selected.value = detail;
    const page = await props.api(
      `/v1/procurement/requests/${id}/manual-reviews`,
    );
    if (ticket === generation && detailTicket === detailGeneration)
      manualReviews.value = page.items;
  } catch (e) {
    if (
      ticket === generation &&
      detailTicket === detailGeneration &&
      e instanceof ApiError &&
      [401, 403, 404].includes(e.status)
    ) {
      selected.value = null;
      manualReviews.value = [];
    }
    throw e;
  }
}
async function decide(decision: string) {
  const value = {
    decision,
    reason: reason.value,
    plan_hash: selected.value.plan_hash,
    gate_id: selected.value.current_gate,
  };
  const body = JSON.stringify({ id: selected.value.id, ...value });
  if (!decisionAttempt || decisionAttempt.body !== body)
    decisionAttempt = { body, key: crypto.randomUUID() };
  await props.api(
    `/v1/approval-requests/${selected.value.id}/decision`,
    post({
      ...value,
      operation_id: decisionAttempt.key,
    }),
  );
  await refresh();
}
function revise() {
  if (!canRevise.value) return;
  const context = selected.value.snapshot.procurement;
  revisedFrom.value = selected.value.id;
  reviewedScope.value = selected.value.revision_scope;
  revisionPurpose.value = context.purpose;
  revisionDepartment.value = context.department_id;
  revisionExceptionReason.value = "";
  const kept = selected.value.revision_scope?.seats || [];
  const sources = [
    ...context.quotes.map((q: any, index: number) => ({
      ...q,
      order_id: selected.value.execution?.steps?.find(
        (s: any) =>
          s.step_id === `order_${index + 1}` && s.status === "succeeded",
      )?.result?.id,
    })),
    ...(context.reused_licenses || []),
  ];
  revisionLines.value = sources.flatMap((q: any) => {
    const order = q.order_id;
    const people = context.assignments?.[q.item_id] || [];
    const remaining = people.filter(
      (p: any) =>
        !kept.some(
          (s: any) =>
            s.order_id === order && s.identity_user_id === p.identity_user_id,
        ),
    );
    const quantity = q.quantity - (people.length - remaining.length);
    return quantity
      ? [
          {
            item_id: q.item_id,
            quantity,
            assignee_ids: remaining.map((p: any) => p.person_id),
            quote: null,
            reuse_order_id: order,
          },
        ]
      : [];
  });
  notice.value = "修改后重新报价和确认，将生成关联的新版本并重新审批。";
}
async function refund() {
  const path = `/v1/procurement/requests/${selected.value.id}/refunds`;
  const body = {
    order_id: refundOrder.value,
    amount_cents: refundAmount.value,
    reason: refundReason.value,
  };
  const result = await sendAttempt(attemptFor(path, body), body);
  if (!result) return;
  if (result.status === "manual_review_required") {
    correction.value = null;
    notice.value = `已登记人工审核，负责人 ${result.owner_id}；退款未确认，余额未回账。`;
    await open(selected.value.id);
  } else {
    selected.value = result;
    correction.value = null;
    notice.value = "退款需主管确认及独立财务批准，确认收据后才回账。";
    await refresh();
  }
}
async function cancel() {
  if (!cancellationReason.value.trim()) throw new Error("请填写取消原因");
  const value = {
    plan_hash: selected.value.plan_hash,
    reason: cancellationReason.value.trim(),
  };
  const body = JSON.stringify({ id: selected.value.id, ...value });
  if (!cancellationAttempt || cancellationAttempt.body !== body)
    cancellationAttempt = { body, key: crypto.randomUUID() };
  await props.api(
    `/v1/approval-requests/${selected.value.id}/cancellation`,
    post({ ...value, operation_id: cancellationAttempt.key }),
  );
  await refresh();
}
async function publish() {
  const ticket = generation;
  thresholdError.value = '';
  let cents: number;
  try { cents = yuanToCents(thresholdYuan.value); }
  catch (e) {
    thresholdError.value = (e as Error).message;
    document.getElementById('threshold-yuan')?.focus();
    return;
  }
  if (!window.confirm(`发布规则：${money(policy.value?.threshold_cents)} → ${money(cents)}。${effectiveAt.value || '立即生效'}。在途申请由后端重新核验，历史批准快照保留。理由：${policyReason.value}`)) return;
  await props.api(
    "/v1/procurement/threshold",
    post({
      threshold_cents: cents,
      reason: policyReason.value,
      ...(effectiveAt.value
        ? { effective_from: new Date(effectiveAt.value).toISOString() }
        : {}),
    }),
  );
  if (ticket !== generation) return;
  const current = await props.api("/v1/procurement/threshold");
  if (ticket === generation) policy.value = current;
}
watch(
  [() => JSON.stringify(props.identity), () => mode.value, () => workspacePath.value],
  () => {
    generation++;
    busy.value = false;
    selected.value = null;
    account.value = null;
    caps.value = {};
    requests.value = [];
    attempts.value = [];
    entries.value = [];
    lines.value = [{ item_id: "", quantity: 1, assignee_ids: [], quote: null }];
    revisionLines.value = [];
    purpose.value = "";
    revisionPurpose.value = "";
    revisionDepartment.value = "";
    cancellationReason.value = "";
    cancellationAttempt = null;
    decisionAttempt = null;
    refundOrder.value = "";
    refundReason.value = "";
    reason.value = "";
    exceptionReason.value = "";
    revisionExceptionReason.value = "";
    error.value = "";
    notice.value = "";
    revisedFrom.value = null;
    onboardingIds.value = [];
    onboardingPeople.value = [];
    void act(load);
  },
);
onMounted(() => {
  void act(load);
  timer = setInterval(() => {
    if (!polling && allocationCheckGeneration.value !== generation) {
      const ticket = generation;
      polling = true;
      void refresh(false, true)
        .catch((e) => {
          if (ticket !== generation) return;
          if (e instanceof ApiError && [401, 403, 404].includes(e.status)) {
            generation++;
            busy.value = false;
            selected.value = null;
            requests.value = [];
            manualReviews.value = [];
            account.value = null;
            entries.value = [];
            caps.value = {};
            workspaceState.value = undefined;
            workspaceQuoteSignature.value = "";
            if (workspaceAttempt) {
              workspaceWriteFenced.value = true;
              workspaceRetryAvailable.value = false;
            }
            if (timer) clearInterval(timer);
          }
          error.value = e instanceof Error ? e.message : "采购进度读取失败";
        })
        .finally(() => {
          polling = false;
        });
    }
  }, 3000);
});
onUnmounted(() => {
  generation++;
  if (timer) clearInterval(timer);
});
</script>
<template>
  <section class="panel procurement-panel">
    <div class="page-heading">
      <div>
        <p class="eyebrow">可信报价、审批与交付</p>
        <h1>{{ mode === 'ledger' ? '财务账务' : mode === 'rules' ? '规则配置' : '软件采购' }}</h1>
        <p>{{ mode === 'ledger' ? '当前授权公司账户与真实流水；查账权限不构成付款执行权。' : mode === 'rules' ? '当前生效规则与只读历史版本。' : '可信商品目录、采购申请与交付；审批后后台自动办理。' }}</p>
      </div>
      <button :disabled="busy" @click="act(workspaceWriteFenced ? reloadWorkspace : load)">{{ workspaceWriteFenced ? '刷新并核对' : '刷新' }}</button>
    </div>
    <p v-if="error" role="alert" class="error">{{ error }}</p>
    <template v-if="mode === 'procurement'">
    <section v-if="workspacePath" aria-label="对话采购草稿">
      <h2>对话采购草稿</h2>
      <p v-if="workspaceState?.request_ref">原申请编号 {{ workspaceState.request_ref.id }}</p>
      <template v-else-if="workspaceState?.draft">
        <p>已保存版本 {{ workspaceState.version }} · {{ workspaceState.draft.assignment_intent === 'buy_then_assign' ? '先买后分配' : '提交前指定接收人' }}</p>
        <p v-if="workspaceState.draft.budget_cents !== null">本次预算上限 {{ money(workspaceState.draft.budget_cents) }}</p>
      </template>
      <button v-if="workspaceRetryAvailable" type="button" :disabled="busy" @click="act(retryWorkspaceAttempt)">重试原提交</button>
      <p v-else-if="pendingQuantityItems.length">尚待填写数量：{{ pendingQuantityItems.join('、') }}</p>
      <p v-else-if="!workspaceState?.draft && !workspaceState?.request_ref && !workspaceWriteFenced && !busy && !error">当前没有可在工作台继续的草稿。</p>
       <button v-if="!editableWorkspace && !workspaceWriteFenced" type="button" :disabled="busy" @click="returnToConversation">返回原会话</button>
       <p v-if="workspaceState?.request_ref">会话修订草稿在原会话中管理。这里仅显示已关联的原申请。</p>
    </section>
    <section v-if="attempts.length && caps.can_create" aria-label="操作恢复">
      <h2>恢复已提交操作</h2>
      <p>刷新或响应中断后，按原确认内容和业务键查询办理结果；不会另开一笔。</p>
      <ul>
        <li v-for="attempt in attempts" :key="attempt.key">
          {{
            attempt.path.endsWith("/refunds")
              ? "退款"
              : attempt.path.endsWith("/revise")
                ? "修订"
                : "采购"
          }}： 原业务键 {{ attempt.key }}
          <span v-if="attempt.resultId"> · {{ attempt.resultId }}</span>
          <button :disabled="busy" @click="act(() => recoverAttempt(attempt))">
            恢复原操作
          </button>
        </li>
      </ul>
    </section>
    <p v-if="displayNotice" role="status" class="notice">{{ displayNotice }}</p>
    <p v-if="policy">
      当前高额阈值 {{ money(policy.threshold_cents) }} ·
      {{ policy.policy_version }}。达到阈值须主管及独立财务批准。
    </p>
    <h2>可信商品目录</h2>
    <table>
      <thead>
        <tr>
          <th>商品</th>
          <th>供应商</th>
          <th>单价</th>
          <th>当前可购库存</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="item in items" :key="item.item_id">
          <td>{{ item.name }}</td>
          <td>{{ item.vendor }}</td>
          <td>{{ money(item.unit_price_cents) }}</td>
          <td>{{ item.available_seats ?? item.seats }}</td>
        </tr>
      </tbody>
    </table>
    <form
      v-if="caps.can_create && (!workspacePath || editableWorkspace || revisedFrom)"
      :aria-busy="busy"
      :inert="busy"
      @submit.prevent="act(submit)"
    >
      <h2>{{ revisedFrom ? "重新报价与确认" : "提交采购申请" }}</h2>
      <label v-if="caps.can_prepare_onboarding_demand && !workspacePath"
        >整单入职人员（选填，多选）<select
          v-model="onboardingIds"
          multiple
          @change="
            lines.forEach((l) => {
              l.quantity = onboardingIds.length || 1;
              l.assignee_ids = [];
              l.quote = null;
            })
          "
        >
          <option
            v-for="p in onboardingPeople"
            :key="p.person_id"
            :value="p.person_id"
          >
            {{ p.display_name }} · {{ p.department_id }}
          </option>
        </select></label
      >
      <p v-if="onboardingIds.length">
        各商品数量须等于整单人员数。付款后保留已购待分配状态，各人员入职引用本申请编号领取原席位。
      </p>
      <section v-if="initialPurpose" aria-label="自然语言采购需求核对">
        <p>{{ initialPurpose }}</p>
        <button
          type="button"
          :disabled="busy"
          @click="editingPurpose = initialPurpose"
        >
          确认将描述作为采购用途
        </button>
        <p>商品、数量和使用人需逐项确认；价格仅来自可信报价。</p>
      </section>
      <label
        >用途<textarea
          v-model="editingPurpose"
          name="purpose"
          :disabled="busy || (workspaceWriteFenced && !revisedFrom)"
          required
          maxlength="500"
        /></label
      ><label
        >费用归属部门<input v-model="editingDepartment" name="department_id" required :readonly="!!workspacePath && !revisedFrom"
      /></label>
      <p>
        费用归属不代表部门预算余额；本期没有资金冻结。使用人须在职且具备供应方身份映射。
      </p>
      <label
        >重复采购或团队超额的业务增量说明<textarea
          v-model="editingExceptionReason"
          :disabled="workspaceWriteFenced && !revisedFrom"
          maxlength="500"
        />
      </label>
      <fieldset v-for="(line, index) in editingLines" :key="index" :disabled="busy || (workspaceWriteFenced && !revisedFrom)">
        <legend>商品 {{ index + 1 }}</legend>
        <label
          >商品<select
            aria-label="商品"
            v-model="line.item_id"
            :name="`lines.${index}.item_id`"
            :disabled="structuredWorkspaceEdit && index < (workspaceState?.draft?.lines.length ?? 0)"
            required
            @change="line.quote = null"
          >
            <option value="" disabled>选择商品</option>
            <option
              v-for="item in items"
              :key="item.item_id"
              :value="item.item_id"
            >
              {{ item.name }}
            </option>
          </select></label
        >
        <label
          >数量<input
            aria-label="数量"
            v-model.number="line.quantity"
            :name="`lines.${index}.quantity`"
            type="number"
            min="1"
            :max="workspacePath ? 10 : 1000"
            required
            @change="line.quote = null"
        /></label>
        <label v-if="!workspacePath"
          >采购来源<select
            v-model="line.reuse_order_id"
            @change="line.quote = null"
          >
            <option :value="undefined">新购</option>
            <option
              v-for="license in licenses.filter(
                (l) => l.item_id === line.item_id,
              )"
              :key="license.order_id"
              :value="license.order_id"
            >
              复用 {{ license.order_id }} · 空闲 {{ license.available }}
            </option>
          </select></label
        >
        <label
          >使用人<select
            aria-label="使用人"
            v-model="line.assignee_ids"
            :name="`lines.${index}.assignee_ids`"
            multiple
          >
            <option
              v-for="person in people"
              :key="person.id"
              :value="person.id"
            >
              {{ person.id }} · {{ person.department_id }}
            </option>
          </select></label
        >
        <p v-if="workspacePath">待指定接收人：{{ Math.max(0, Number(line.quantity) - line.assignee_ids.length) }} 席</p>
        <p v-if="structuredWorkspaceEdit && confirmed && structuredQuote?.lines[index]">
          复用 {{ structuredQuote.lines[index].reuse }} 席 · 新购 {{ structuredQuote.lines[index].purchase }} 席
        </p>
        <p v-if="line.quote && (!workspacePath || revisedFrom || workspaceQuoteSignature === JSON.stringify(editedDemand()))">
          报价 {{ line.quote.quote_id }} · {{ line.quote.catalog_version }} ·
          {{ money(line.quote.total_cents) }}；税费
          {{ money(line.quote.tax_cents) }}，费用
          {{ money(line.quote.fees_cents) }}，折扣
          {{ money(line.quote.discount_cents) }}；有效至
          {{ localTime(line.quote.valid_until) }}（上海时间）
          <span v-if="line.quote.billing_model === 'fixed_term_prepaid'">
            ；一次性预付
            {{ line.quote.term_days }} 天，不自动续费，后续应付为零。
          </span>
        </p>
        <button
          v-if="editingLines.length > 1 && (!workspacePath || revisedFrom || (structuredWorkspaceEdit && index >= (workspaceState?.draft?.lines.length ?? 0)))"
          type="button"
          @click="editingLines.splice(index, 1)"
        >
          删除此行
        </button>
      </fieldset>
      <button
        v-if="!workspacePath || structuredWorkspaceEdit"
        type="button"
        :disabled="busy || lines.length >= 5"
        @click="
          lines.push({
            item_id: '',
            quantity: 1,
            assignee_ids: [],
            quote: null,
          })
        "
      >
        增加商品</button
      ><button type="button" :disabled="busy || workspaceWriteFenced || exceedsPaidQuantity" @click="act(getQuotes)">
        获取可信报价
      </button>
      <p>整单应付 {{ workspacePath && !revisedFrom && (!confirmed || !workspaceQuoteSignature) ? '待报价' : money(total) }}</p>
      <section v-if="revisedFrom && reviewedScope?.available" aria-label="修订金额核对">
        <p><span>原单已付</span> {{ money(reviewedScope.paid_cents) }}</p>
        <p><span>剩余应付</span> {{ confirmed ? money(total) : '待重新报价' }}</p>
        <p><span>整单审批口径</span> {{ confirmed ? money(total + reviewedScope.paid_cents) : '待重新报价' }}</p>
      </section>
      <button :disabled="busy || !confirmed || exceedsPaidQuantity || (!!workspacePath && !revisedFrom && !workspaceReady)">确认报价并提交</button>
      <template v-if="workspacePath">
        <button v-if="!revisedFrom" type="button" :disabled="busy || workspaceWriteFenced" @click="act(saveAndReturn)">保存并返回</button>
        <button type="button" :disabled="busy" @click="returnToConversation">放弃修改并返回</button>
      </template>
    </form>
    <h2>采购进度与待办</h2>
    <ul>
      <li v-for="row in activeRequests" :key="row.id">
        <button :disabled="busy && allocationCheckGeneration !== generation" @click="act(() => open(row.id), true)">
          {{ row.summary?.purpose || row.id }} ·
          {{ labels[row.status] || row.status }} ·
          {{ gateNames[row.current_gate] || row.current_gate }}
        </button>
      </li>
    </ul>
    <section v-if="closedRequests.length" aria-label="已结案历史">
      <h2>已结案历史</h2>
      <ul>
        <li v-for="row in closedRequests" :key="row.id">
          <button type="button" :disabled="busy" @click="act(() => open(row.id), true)">{{ row.id }}</button>
          · {{ row.summary?.purpose || '采购申请' }} · {{ manualClosureCounts(row.manual_closure, 'history') }}
          <p>结案原因：{{ row.manual_closure.reason }}</p>
        </li>
      </ul>
    </section>
    <article v-if="selected" class="notice">
      <form v-if="canManualClose" aria-label="人工结案" @submit.prevent="act(submitManualClosure)">
        <h3>人工结案</h3>
        <label>结案原因<textarea v-model="closureReason" required maxlength="1000" :disabled="busy" /></label>
        <button type="submit" :disabled="busy || !closureReason.trim()">确认人工结案</button>
        <p v-if="closureError" role="alert">{{ closureError }}</p>
      </form>
      <CorrectionPanel
        :key="selected.id"
        :record="selected"
        kind="approval"
        :api="api"
        :can-return="!selectedClosed && (selected.can_return_correction ?? !!selected.can_decide)"
        :disabled="busy"
        :requester="!selectedClosed && selected.requester === identity.id"
        @refresh="refresh"
        @resume="act(() => resumeCorrection($event))"
      />
      <StageTimeline :selected="selected" :api="api" />
      <p>{{ nextAction(selected) }}</p>
      <PlanDag :steps="selected.snapshot?.plan?.steps || []" />
      <p
        v-for="related in selected.procurement_relations || []"
        :key="related.id"
      >
        {{
          related.direction === "parent"
            ? "来源申请"
            : related.kind === "refund"
              ? "退款申请"
              : "关联新版本"
        }}
        <button :disabled="busy" @click="act(() => open(related.id))">
          {{ related.id }}
        </button>
        · {{ labels[related.status] || related.status }}
      </p>
      <h3>申请 {{ selected.id }}</h3>
      <p aria-label="当前申请状态">
        {{ labels[selected.status] || selected.status }} ·
        {{ waitingReason(selected.waiting_reason) }}
      </p>
      <p>
        用途 {{ selected.snapshot?.procurement?.purpose }} · 费用归属
        {{ selected.snapshot?.procurement?.department_id }} · 批准整单金额
        {{
          money(
            selected.snapshot?.procurement?.total_cents +
              (selected.snapshot?.procurement?.source_revision?.paid_cents ||
                0),
          )
        }}。 提交规则 {{ selected.snapshot?.procurement?.policy_version }}，阈值
        {{ money(selected.snapshot?.procurement?.threshold_cents) }}。
      </p>
      <p v-if="selected.snapshot?.procurement?.source_demand">
        引用整单
        {{
          selected.snapshot.procurement.source_demand.request_id
        }}，本次只交付原已购许可。
      </p>
      <table v-if="selected.snapshot?.procurement?.quotes?.length">
        <thead>
          <tr>
            <th>商品 / 供应商</th>
            <th>数量</th>
            <th>应付</th>
            <th>报价版本 / 有效期</th>
          </tr>
        </thead>
        <tbody>
          <tr
            v-for="q in selected.snapshot.procurement.quotes"
            :key="q.quote_id || q.item_id"
          >
            <td>{{ q.name }} / {{ q.vendor }}</td>
            <td>{{ q.quantity }}</td>
            <td>{{ money(q.total_cents) }}</td>
            <td>
              {{ q.quote_id }} / {{ q.catalog_version }} /
              {{ localTime(q.valid_until) }}
            </td>
          </tr>
        </tbody>
      </table>
      <p
        v-for="(people, item) in selected.snapshot?.procurement?.assignments ||
        {}"
        :key="String(item)"
      >
        {{ item }} 使用人：{{
          people.map((p: any) => p.person_id).join("、") || "待分配"
        }}
      </p>
      <p
        v-for="license in selected.snapshot?.procurement?.reused_licenses || []"
        :key="license.order_id"
      >
        复用原订单 {{ license.order_id }} · {{ license.item_id }} ·
        {{ license.quantity }} 席，零扣款。
      </p>
      <EvidenceExcerpt :evidence="selected.snapshot?.evidence || []" compact />
      <section
        v-if="selected.snapshot?.procurement?.source_revision"
        aria-label="保留的采购事实"
      >
        <h3>保留的原订单与交付</h3>
        <p>
          原需求已付款
          {{
            money(selected.snapshot.procurement.source_revision.paid_cents)
          }}； 原已交付
          {{ selected.snapshot.procurement.source_revision.seats.length }}
          个席位保留。 原收据只读引用，本次不会再次扣款或重建这些席位。
        </p>
        <ul>
          <li
            v-for="order in selected.snapshot.procurement.source_revision
              .orders"
            :key="order.order_id"
          >
            {{
              items.find((item: any) => item.item_id === order.item_id)?.name ||
              order.item_id
            }}： 原已购 {{ order.quantity }} 席 · {{ money(order.total_cents) }}
          </li>
        </ul>
        <details
          v-if="selected.snapshot.procurement.source_revision.seats.length"
        >
          <summary>原交付记录</summary>
          <p
            v-for="seat in selected.snapshot.procurement.source_revision.seats"
            :key="seat.seat_id"
          >
            {{
              items.find((item: any) => item.item_id === seat.item_id)?.name ||
              seat.item_id
            }}
            · 原已交付，席位 {{ seat.seat_id }}
          </p>
        </details>
      </section>
      <ol>
        <li v-for="gate in selected.gates" :key="gate.gate_id">
          {{ stageName(selected, gate.gate_id) }}：{{
            labels[gate.status] || gate.status
          }}
          · {{ gate.decision?.actor || "尚未签字"
          }}<span v-if="gate.contract.confirmation_only"
            >（仅业务确认，无资金效果）</span
          >
        </li>
      </ol>
      <form
        v-if="!selectedClosed && selected.can_decide"
        @submit.prevent="act(() => decide('approve'))"
      >
        <label>审批理由<textarea v-model="reason" required /></label
        ><button :disabled="busy">批准当前关口</button
        ><button
          type="button"
          :disabled="busy"
          @click="act(() => decide('reject'))"
        >
          拒绝
        </button>
      </form>
      <ul>
        <li v-for="step in selected.execution?.steps || []" :key="step.step_id">
          {{ operationName(step.operation) }} ·
          {{ labels[step.status] || step.status }} ·
          {{ step.result?.id || step.code }}
        </li>
      </ul>
      <form v-if="canAllocate" aria-label="分配已付席位" @submit.prevent="act(submitBatch)">
        <h3>分配已付席位</h3>
        <p>原订单 {{ selected.allocation_scope.order_id }} · {{ selected.allocation_scope.item_id }} · 已付款 {{ money(selected.revision_scope.paid_cents) }}</p>
        <p>已交付 {{ selected.procurement_result.delivered_seats }}/{{ selected.procurement_result.expected_seats }} · 待交付 {{ selected.procurement_result.pending_seats }} 席</p>
        <label>本批接收人<select v-model="batchPeople" multiple required :disabled="busy">
          <option v-for="p in people" :key="p.id" :value="p.id">{{ p.display_name || p.id }} · {{ p.department_id }}</option>
        </select></label>
        <button type="button" :disabled="busy || !batchBody" @click="act(reviewBatch)">核对本批分配</button>
        <p v-if="batchReview?.signature === batchSignature">
          本批 {{ batchPeople.length }} 席：{{ batchPeople.join('、') }} · 新增应付 {{ money(batchReview.payable) }} ·
          整单审批口径 {{ money(batchReview.amount) }} · {{ batchReview.finance ? '主管业务确认、独立财务批准' : '主管业务确认' }}
        </p>
        <button type="submit" :disabled="busy || !batchBody || batchReview?.signature !== batchSignature">确认并提交本批审批</button>
      </form>
      <section v-else-if="!selectedClosed && selectedHasPendingVerification" aria-label="分配状态">
        <p>待核对席位暂不可分配。</p>
        <button
          v-if="canCheckAllocation"
          type="button"
          :disabled="busy"
          @click="act(checkAllocation)"
        >查看核对结果</button>
      </section>
      <p v-else-if="!selectedClosed && selected.allocation_scope?.available === false" aria-label="分配状态">
        <template v-if="canContinueViaRevision">当前不开放分批分配入口，可通过下方“修改并重新报价”继续办理。</template>
        <template v-else>暂不可分配，仅供核对。</template>
        <template v-if="!canContinueViaRevision || typeof selected.can_revise !== 'boolean'">
          {{ allocationMessages[selected.allocation_scope.reason] ||
            (selected.allocation_scope.forbidden ? '无权查看关联申请或分配此订单的席位。' : '原单资格尚未证实。') }}
        </template>
      </p>
      <BusinessSummary v-if="selected.business" :business="selected.business" :manual-closure="selected.manual_closure" />
      <ProcurementOutcome v-else :result="selected.procurement_result" :manual-closure="selected.manual_closure" />
      <button v-if="canCheckLateReceipts" type="button" :disabled="busy" @click="act(checkLateReceipts)">核对迟到回执</button>
      <p v-if="selected.procurement_result && !selectedClosed">
        {{ selected.snapshot?.procurement?.refund ? "退款" : "交付" }}：{{
          selected.snapshot?.procurement?.refund &&
          selected.procurement_result.status === "delivered"
            ? "退款收据已确认"
            : labels[selected.procurement_result.status] ||
              selected.procurement_result.status
        }}，处理责任人
        {{ selected.procurement_result.owner_id }}
      </p>
      <p
        v-for="review in selected.snapshot?.procurement?.review_reasons || []"
        :key="review"
      >
        主管须核对：{{ review }}；业务增量说明
        {{ selected.snapshot.procurement.exception_reason }}
      </p>
      <form
        v-if="
          refundableOrders.length &&
          (selected.requester === identity.id || caps.can_read_account) &&
          !selectedHasPendingVerification
        "
        @submit.prevent="act(refund)"
      >
        <h3>按原付款申请退款</h3>
        <label
          >原订单<select v-model="refundOrder" required>
            <option
              v-for="oid in refundableOrders"
              :key="oid"
              :value="oid"
            >
              {{ oid }}
            </option>
          </select></label
        ><label
          >申请退款（整数分）<input
            v-model.number="refundAmount"
            type="number"
            min="1"
            required /></label
        ><label
          >退款原因<textarea
            v-model="refundReason"
            required
            maxlength="500"
          /></label
        ><button :disabled="busy">提交退款审核</button>
        <p>
          未开通七天内支持批准金额退款；开通、超窗或比例争议进入财务人工核查，未确认不回账。
        </p>
      </form>
      <SeatRefundForm v-if="selected.business?.delivery && Object.hasOwn(selected.business.delivery, 'historical_deliveries')"
        :key="`seat-refunds:${selected.id}`" :api="api" :request-id="selected.id" :identity-key="JSON.stringify(identity)" :disabled="busy" />
      <p v-for="review in manualReviews" :key="review.id">
        人工审核 {{ review.status }} · 负责人 {{ review.owner_id }} ·
        {{ review.reason }}
      </p>
      <button v-if="canRevise" @click="revise">
        修改并重新报价
      </button>
      <form
        v-if="
          !selectedClosed && selected.requester === identity.id &&
          !['succeeded', 'cancelled', 'rejected'].includes(selected.status)
        "
        @submit.prevent="act(cancel)"
      >
        <label
          >取消原因<input v-model="cancellationReason" required maxlength="500"
        /></label>
        <button :disabled="busy || !cancellationReason.trim()">
          停止后续办理
        </button>
      </form>
    </article>
    </template>
    <section v-if="mode === 'ledger' && caps.can_read_account">
      <h2>账户与真实分页流水</h2>
      <p v-if="account">
        余额 {{ money(account.balance_cents) }}，可用
        {{ money(account.available_balance_cents) }}，流水合计
        {{ money(account.journal_total_cents) }}，{{
          account.reconciled ? "已对账" : "待对账"
        }}。无冻结资金。
      </p>
      <DataState v-else :state="busy ? 'loading' : 'unknown'" message="账户尚未完成读取或核验，余额未知。" />
      <button :disabled="busy" @click="act(() => loadLedger())">
        核对账户
      </button>
      <table>
        <thead>
          <tr>
            <th>序号</th>
            <th>类型</th>
            <th>订单</th>
            <th>变化</th>
            <th>结余</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="entry in entries" :key="entry.id">
            <td>{{ entry.id }}</td>
            <td>{{ entryLabels[entry.entry_type] || '待核实类型' }}<small>{{ entry.entry_type }}</small></td>
            <td>{{ entry.order_id }}</td>
            <td>{{ money(entry.amount_cents) }}</td>
            <td>{{ money(entry.balance_after_cents) }}</td>
          </tr>
        </tbody>
      </table>
      <button
        v-if="nextAfter"
        :disabled="busy"
        @click="act(() => loadLedger(true))"
      >
        加载下一页
      </button>
    </section>
    <DataState v-if="mode === 'ledger' && !busy && !caps.can_read_account" state="forbidden" />
    <template v-if="mode === 'rules' && caps.can_manage_threshold">
    <p v-if="policy" aria-label="当前有效规则">当前有效版本 {{ policy.policy_version }}：{{ money(policy.threshold_cents) }}（含）起需独立财务批准。</p>
    <section>
      <h2>发布金额规则</h2>
      <form @submit.prevent="act(publish)">
        <Field id="threshold-yuan" label="高额阈值（元，含）" :error="thresholdError">
          <template #default="{ describedby }"><input id="threshold-yuan" v-model="thresholdYuan" :disabled="busy" inputmode="decimal" :aria-describedby="describedby" :aria-invalid="!!thresholdError" required /></template>
        </Field>
        <p>达到当前阈值须独立财务批准；生效与在途申请影响由后端重新校验。</p>
        <label
          >生效时间（留空立即）<input
            v-model="effectiveAt"
            :disabled="busy"
            type="datetime-local" /></label
        ><label>修改理由<textarea v-model="policyReason" :disabled="busy" required /></label
        ><button :disabled="busy">发布新版本</button>
      </form>
    </section>
    <h2>规则历史</h2>
    <ul>
      <li v-for="rule in policy?.history || []" :key="rule.policy_version">
        {{ rule.policy_version }} · {{ money(rule.threshold_cents) }} ·
        {{ rule.effective_from || "初始默认" }} · {{ rule.created_by }} ·
        {{ rule.reason }}
      </li>
    </ul>
    </template>
    <DataState v-if="mode === 'rules' && !busy && !caps.can_manage_threshold" state="forbidden" />
  </section>
</template>
<style scoped>
.procurement-panel {
  min-width: 0;
  overflow-wrap: anywhere;
}
input,
select,
textarea {
  max-width: 100%;
  box-sizing: border-box;
}
table {
  display: block;
  max-width: 100%;
  overflow-x: auto;
}
@media (max-width: 600px) {
  label {
    display: flex;
    margin: 0.5rem 0;
  }
  textarea {
    min-width: 0 !important;
    width: 100%;
  }
  fieldset {
    min-width: 0;
    padding: 0.75rem;
  }
  button {
    white-space: normal;
  }
}
fieldset {
  margin: 1rem 0;
  padding: 1rem;
  border: 1px solid #cbd5e1;
  border-radius: 0.5rem;
}
label {
  display: inline-flex;
  flex-direction: column;
  gap: 0.3rem;
  margin: 0.5rem;
  vertical-align: top;
}
textarea {
  min-width: 18rem;
  min-height: 4rem;
}
select[multiple] {
  min-width: 12rem;
  min-height: 5rem;
}
table {
  width: 100%;
  border-collapse: collapse;
  margin: 1rem 0;
}
th,
td {
  min-width: 5rem;
  text-align: left;
  padding: 0.6rem;
  border-bottom: 1px solid #e2e8f0;
}
td:nth-child(3) {
  white-space: nowrap;
}
button {
  margin: 0.3rem;
}
article {
  margin: 1rem 0;
  overflow-wrap: anywhere;
}
</style>
