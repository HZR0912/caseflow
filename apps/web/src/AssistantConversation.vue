<script lang="ts">
import { nextTick, watch } from 'vue';
import type { ProcurementInquiryResult } from './procurement-inquiry';
import { token } from './session';
import { routeHash } from './workspace-route';

// App remounts the assistant while revalidating navigation. Pass only this saved
// turn's read-only result to the destination, never through persistent storage.
type ReadyConsultation = {
  sid: string;
  turnKey: string;
  inquiry: ProcurementInquiryResult;
  message?: string;
};
let pendingConsultation: { value: ReadyConsultation; api: unknown; clear: () => void } | undefined;

function offerConsultation(value: ReadyConsultation, api: unknown) {
  pendingConsultation?.clear();
  const intendedHash = routeHash('assistant/' + value.sid);
  const checkRoute = () => {
    if (location.hash !== intendedHash) clear();
  };
  const clear = () => {
    if (pendingConsultation?.clear !== clear) return;
    pendingConsultation = undefined;
    clearTimeout(timeout);
    stopIdentityWatch();
    window.removeEventListener('hashchange', checkRoute);
  };
  const stopIdentityWatch = watch(token, clear, { flush: 'sync' });
  const timeout = setTimeout(clear, 30_000);
  window.addEventListener('hashchange', checkRoute);
  pendingConsultation = { value, api, clear };
  // An in-place prop update can take the result by the next tick; a remount
  // can take it later, but only if its route actually changed to this sid.
  void nextTick(checkRoute);
}
</script>

<script setup lang="ts">
import BusinessSummary from './BusinessSummary.vue';
import FollowupPanel from './FollowupPanel.vue';
import { computed, h, onBeforeUnmount, onMounted, ref, type FunctionalComponent } from "vue";
import EvidenceExcerpt from "./EvidenceExcerpt.vue";
import ProcurementAssistant from "./ProcurementAssistant.vue";
import { requestProcurementInquiry, requestProcurementIntake, type ProcurementInquiryTopic, type ProcurementIntakeInput, type ProcurementIntakeRouting } from './procurement-inquiry';
import { procurementWorkspacePath, readWorkspaceAttempt, workspaceAttemptSlot, type ProcurementWorkspaceState } from './procurement-workspace-draft';
import ProcurementOutcome from "./ProcurementOutcome.vue";
import OnboardingAssistant from "./OnboardingAssistant.vue";
import PersonnelAssistant from "./PersonnelAssistant.vue";
import { money } from "./money";
import { ApiError } from "./session";
import { assistantErrorMessage, classifyAssistantError, type AssistantErrorContext } from "./assistantErrors";
import type { BusinessType } from "./workflow";
import { readThinkingMode, thinkingModeFields, writeThinkingMode, type ThinkingMode } from './thinking-mode';
import type { WorkspaceCapabilities } from "./workspace-capabilities";
const props = defineProps<{
  api: (path: string, init?: RequestInit) => Promise<any>;
  entryApi?: (path: string, init?: RequestInit) => Promise<any>;
  conversationId?: string;
  capabilities: Partial<WorkspaceCapabilities>;
  // 外壳侧栏里的挂载点；单独挂载（测试）时为空，会话列表就地渲染。
  sideTarget?: HTMLElement | null;
}>();
const emit = defineEmits<{
  select: [id: string];
  open: [business: BusinessType];
  'procurement-workspace': [conversationId: string];
}>();
const labels: Record<BusinessType, string> = {
  onboarding: "入职资源",
  procurement: "软件采购",
  offboarding: "离职交接",
  role_change: "转岗与临时权限",
};
const businessHints: Record<BusinessType, string> = {
  onboarding: "依据已确认的人事记录准备账号与岗位资源",
  procurement: "查目录和可复用许可，取供应方报价",
  offboarding: "盘点名下资源，安排接收人",
  role_change: "转岗、调权、临时授权",
};
const businessIds = Object.keys(labels) as BusinessType[];
const items = ref<any[]>([]),
  current = ref<any>(null),
  proposal = ref<any>(null),
  events = ref<any[]>([]),
  unfinishedItems = ref<any[]>([]);
const selectedUnfinished = ref<{
  requestId: string;
  correctionId: string;
  retainedCount: number;
  seq: number;
} | null>(null);
const shortBusinessLabels: Record<BusinessType, string> = {
  onboarding: "入职",
  procurement: "采购",
  offboarding: "离职",
  role_change: "转岗",
};
function undoHint(type: BusinessType) {
  if (type === "onboarding")
    return "要撤回已办成的部分，由 HR 或安全管理员发起入职回滚";
  if (type === "procurement")
    return "已付款的订单可以在采购工作区申请退款";
  if (type === "role_change")
    return "已改动的权限由有恢复授权的人发起恢复";
  return "";
}
function resumeUnfinished(item: any) {
  if (activeSuccessor.value || successorBoundary.value > 0) return;
  selectedUnfinished.value = {
    requestId: item.request_ref.id,
    correctionId: item.correction_id || "",
    retainedCount: item.retained_count ?? 0,
    seq: (selectedUnfinished.value?.seq ?? 0) + 1,
  };
  openPane('draft');
}
function updateOnboardingCorrection(id: string) {
  if (!selectedUnfinished.value) return;
  selectedUnfinished.value = id
    ? {
        requestId: "",
        correctionId: id,
        retainedCount:
          id === selectedUnfinished.value.correctionId
            ? selectedUnfinished.value.retainedCount
            : (undefined as any),
        seq: selectedUnfinished.value.seq,
      }
    : null;
}
const assistantRun = ref<any>(null);
const activeSinceVersion = computed(() => current.value?.active_since_version ?? 0);
const successorBoundary = computed(() => current.value?.successor_discarded_since_version ?? 0);
const hasSuccessorProjection = computed(() => current.value?.business_type === 'procurement' &&
  !!current.value.submissions?.length && Object.hasOwn(current.value, 'active_successor'));
const activeSuccessor = computed(() => {
  const draft = hasSuccessorProjection.value ? current.value.active_successor : null;
  return draft && draft.draft_version > successorBoundary.value ? draft : null;
});
const successorReadOnly = computed(() => (hasSuccessorProjection.value || successorBoundary.value > 0) && !activeSuccessor.value);
const activeRun = computed(() => {
  const run = assistantRun.value;
  if (current.value?.business_type !== 'procurement') return run;
  if (run?.status === 'stale' || (activeSinceVersion.value > 0 && run?.source_version !== current.value.version)) return null;
  return run;
});
const procurementRunFailed = computed(() => {
  const run = activeRun.value;
  return (
    !!run &&
    run.status !== "stale" &&
    run.source_version === current.value?.version &&
    !!(run.result?.reason || run.reason) &&
    (run.status !== "completed" || !run.result?.decision)
  );
});
const procurementExplanation = computed(() => {
  const payload = activeRun.value?.result;
  if (payload?.explanation || !payload?.decision?.choices?.length) return payload?.explanation;
  return { ask: { question: "为谁办理？", type: "person", options: payload.decision.choices.map((p: any) => ({
    value: p.person_id, label: `${p.display_name || p.person_id}（${p.department_id} / ${p.person_id}）`,
  })) } };
});
const explanationAsk = computed(() => activeRun.value?.result?.explanation?.ask);
const activeTurns = computed(() => {
  const view = current.value;
  if (!view) return [];
  if (view.business_type !== 'procurement') return view.turns;
  return view.active_turns ?? (activeSinceVersion.value > 0
    ? view.turns.filter((turn: any) => turn.version >= activeSinceVersion.value) : view.turns);
});
// The timeline retains the whole history; only the active branch reaches the editor.
const businessConversation = computed(() => current.value && {
  ...current.value,
  turns: activeTurns.value.map(({ selected_content, ...turn }: any) => ({
    ...turn, content: selected_content ?? turn.content,
  })),
});
const runOriginal = computed(() => businessConversation.value?.turns.find(
  (turn: any) => turn.turn_key === activeRun.value?.turn_key,
)?.content ?? "");
const conversationAsk = computed(() => {
  const ask = explanationAsk.value;
  if (!ask || (current.value?.business_type === "procurement" && ["item", "quantity", "person"].includes(ask.type))) return null;
  return ask;
});
function chooseExplanation(option: {value: string; label: string}) {
  const type = conversationAsk.value?.type;
  if (!runOriginal.value) return;
  if (type === "business") {
    const business = option.value as BusinessType;
    if (businessIds.includes(business) && canStart(business))
      return run(() => startBusiness(business, runOriginal.value));
  } else {
    const suffix: Record<string, string> = {date: "生效时间 " + option.value, template: "目标岗位 " + option.value, person: "目标人员 " + option.label};
    if (suffix[type]) content.value = runOriginal.value + "，" + suffix[type];
  }
}
const procurementResults = ref<any[]>([]);
// 服务端在会话列表里给出模型是否可用；旧服务端不返回该字段时按“未知”处理，不显示提示。
const modelState = ref<{ available: boolean; reason: string | null } | null>(
  null,
);
const modelAvailable = computed(() => modelState.value?.available);
const supportsThinkingMode = ref<boolean>();
const thinkingPreference = ref(readThinkingMode());
const thinkingUnavailable = computed(() => modelAvailable.value === false || supportsThinkingMode.value === false);
const thinkingMode = computed<ThinkingMode>(() => thinkingUnavailable.value ? 'fast' : thinkingPreference.value);
const thinkingToggleDisabled = computed(() => busy.value || thinkingUnavailable.value);
function toggleThinkingMode() {
  if (thinkingToggleDisabled.value) return;
  thinkingPreference.value = thinkingPreference.value === 'fast' ? 'deep' : 'fast';
  writeThinkingMode(thinkingPreference.value);
}
const ThinkingModeToggle: FunctionalComponent = () => h('button', {
  type: 'button', class: 'composer-mode', disabled: thinkingToggleDisabled.value,
  'aria-label': '深度思考', 'aria-pressed': thinkingMode.value === 'deep',
  title: thinkingUnavailable.value ? '当前不支持深度思考' : undefined,
  onClick: toggleThinkingMode,
}, [h('span', { class: 'composer-mode-icon', 'aria-hidden': 'true' }, '✦'),
  thinkingMode.value === 'deep' ? '深度思考' : '快速思考']);
function submitComposerShortcut(event: KeyboardEvent) {
  if (event.key !== 'Enter' || !(event.ctrlKey || event.metaKey) || event.isComposing || event.keyCode === 229) return;
  event.preventDefault();
  if (event.repeat) return;
  const form = (event.currentTarget as HTMLTextAreaElement).form;
  const submit = form?.querySelector<HTMLButtonElement>('button[type="submit"]');
  if (submit && !submit.disabled) form?.requestSubmit(submit);
}
const entryText = ref("");
const entryNotice = ref("");
type EntryAnswer =
  | { status: 'intake_reply'; message: string; options?: Array<{ value: string; label: string }> }
  | { status: 'other_business'; routing: ProcurementIntakeRouting; message: string };
type EntryTurn = Readonly<{ text: string; intakeKey?: string; mode: ThinkingMode }>;
type EntryHistoryTurn = {
  text: string;
  mode?: ThinkingMode;
  answer?: EntryAnswer;
  inquiry?: ProcurementInquiryResult;
};
const inquiryHistory = ref<EntryHistoryTurn[]>([]);
const latestInquiry = computed(() => {
  const turn = inquiryHistory.value.at(-1);
  return turn?.answer ? undefined : turn?.inquiry;
});
const readyConsultation = ref<ReadyConsultation>();
function takeConsultation(sid?: string) {
  const pending = pendingConsultation;
  readyConsultation.value = undefined;
  if (!pending || pending.api !== props.api) return;
  if (sid && pending.value.sid === sid) readyConsultation.value = pending.value;
  pending.clear();
}
const inquiryItem = ref('');
const entryPending = ref<EntryTurn[]>([]);
// Refusal history is only an interpretation hint, never a resumable intake or a draft turn.
const refusedIntake = ref<string[]>([]);
const MAX_ENTRY_ROUNDS = 8;
let entryMode: 'unified' | 'rules' | undefined;
let entryAskType: string | undefined;
let entryStart: { text: string; explicitButton: boolean; intake: IntakeStart; consultation?: Pick<ReadyConsultation, 'inquiry' | 'message'> } | null = null;
const savedWorkspace = ref<ProcurementWorkspaceState | null>(null);
function inquiryPrices(answer: ProcurementInquiryResult) {
  if (answer.topic !== 'directory_price' || answer.status !== 'found') return [];
  return 'items' in answer ? answer.items : [answer];
}
const hasInquiryPrices = computed(() => !!latestInquiry.value && !!inquiryPrices(latestInquiry.value).length);

const InquiryResult: FunctionalComponent<{ inquiry: ProcurementInquiryResult }> = ({ inquiry }, { slots }) => {
  if (inquiry.status === 'found') {
    if (inquiry.topic === 'directory_price') return inquiryPrices(inquiry).map(row => h('p', { key: row.item.item_id }, [
      `${row.item.name}（${row.item.item_id}）目录单价 ${money(row.unit_price_cents)}；${row.quantity} 席估算 ${money(row.estimate_cents)}（按目录价估算，仅供参考，不构成正式报价）。`,
      ...(slots.default?.(row.item) ?? []),
    ]));
    if (inquiry.topic === 'reusable_license') return inquiry.items.map(row =>
      h('p', { key: row.item_id }, `${row.item_id}：可复用 ${row.available} 席`));
    return [
      h(EvidenceExcerpt, { evidence: inquiry.items }),
      inquiry.approval_threshold && h('p',
        `当前生效的采购审批门槛：${money(inquiry.approval_threshold.threshold_cents)}（${inquiry.approval_threshold.policy_version}）`),
    ];
  }
  if (inquiry.status === 'empty') return h('p', {
    policy: '没有检索到相关的制度原文。',
    reusable_license: '当前可见范围内没有可复用席位。',
    directory_price: '没有查到匹配的目录商品。',
  }[inquiry.topic]);
  if (inquiry.status === 'denied') return h('p', '当前身份没有查询权限。');
  if (inquiry.status === 'incomplete') return h('p', '查询结果不完整，暂不能确认。请补充商品或数量。');
  return h('p', '查询服务暂不可用，尚未取得结果。');
};

function requestsFormalQuote(text: string) {
  return text.split(/[，。；！？,;!?\n]/).some(clause => {
    const quote = /(?:正式\s*(?:供应[商方])?|供应[商方](?:的)?\s*(?:正式)?)\s*的?\s*报价/.exec(clause);
    if (!quote) return false;
    const before = clause.slice(0, quote.index);
    const after = clause.slice(quote.index + quote[0].length);
    const asksForQuote = /给我|帮我|替我|给一[份个]|[想需]要|要一[份个]|取[得到]?|获取|拿|提供|出具|开具|有没有/.test(before)
      || /^\s*(?:单\s*)?(?:呢|吗|是?多少(?:钱)?)?\s*$/.test(after);
    return asksForQuote
      && !/(?:不要|不用|不必|不需要|不想|无需|无须|别)\s*(?:(?:先|再|要|给我|提供|查询|查|看|取[得]?|获取|出|一[份个])\s*)*$/.test(before)
      && !/^\s*(?:单\s*)?(?:先|暂时)?\s*(?:不用|不要|不需要|免了)/.test(after)
      && !/(?:只|仅)(?:想|要|需|用|看|查|问|了解|一下|\s)*(?:目录价|目录单价|估算)/.test(clause);
  });
}

function inquiryTopic(text: string): ProcurementInquiryTopic | null {
  if (/差旅|报销|入职|离职|转岗/.test(text)) return null;
  const procurementScope = inquiryItem.value || /采购|买软件|席位|整单|\b[\w-]+-seat\b|(?:五千|5[,，]?000)元/.test(text);
  if (procurementScope && /谁.{0,4}(批准|审批)|谁来批|谁批|制度|审批规定|财务.{0,3}签字/.test(text)) return 'policy';
  const seatAction = /^(?:(?:请|麻烦|帮我|先|想|我想)\s*)*(?:(?:给|为|替)[^，。；！？,;!?]{1,40}?)?(?:准备|申请|保存|办)\s*(?:\d+|[一二两三四五六七八九十])\s*席(?:位)?\s*[\w-]+-seat(?=\s*(?:[，。；！,;!]|$))/i.test(text.trim());
  if (seatAction && !/只(?:想|要|需)?(?:查|问|估算|核算)|(?:不|别|无需)(?:办理|采购|申请)/.test(text)) return null;
  if (/(?:就|才|再).{0,6}(?:办|申请|用)|优先复用|开始办理采购|申请采购|(?:给我|帮我|我要)(?:办|买|采购)/.test(text)) return null;
  if (/(?:有没有|有无|多少|是否|还有|可有|查询|查一下).{0,12}(?:空席|空闲|空余|可复用)|(?:复用|空席|空闲许可).{0,10}(?:吗|么|多少|几个|几席)/.test(text)) return 'reusable_license';
  const seatQuestion = /^(?:那|那么)?\s*[\d,，一二两三四五六七八九十]+\s*席(?:位)?\s*(合计)?\s*(?:呢|吗)?[？?。\s]*$/.exec(text);
  if (/多少钱|什么价|价格|目录价|估算|单价|采购目录|商品目录|软件目录|目录里|(?:哪些|什么)(?:软件|商品|产品|席位).{0,12}(?:采购|购买|能买|可买)|(?:列出|浏览|看看|查看)(?:全部|所有|可采购|可买)?(?:软件|商品|产品|席位)|比价|差价|哪(?:个|款|种).{0,6}(?:便宜|贵|划算)/.test(text) ||
      (seatQuestion && (seatQuestion[1] || inquiryItem.value || hasInquiryPrices.value)) ||
      (hasInquiryPrices.value && /^(?:那)?(?:换成|换个|换一[个款种]|换看|这[个款种]|那[个款种])/.test(text.trim())) ||
      (procurementScope && /比较|对比|贵多少|便宜多少|费用|价钱|成本/.test(text))) return 'directory_price';
  return null;
}
const routingResult = ref<any>(null);
const routingClarification = ref<BusinessType | null>(null);
type PolicyExcerpt = {
  chunk_id: string;
  version: string;
  citation: string;
  quote: string;
  char_start: number;
  char_end: number;
};
type PolicySearch = { items: PolicyExcerpt[] } | { message: string };
const policySearch = ref<PolicySearch | null>(null);
let policyGeneration = 0;
function clearPolicySearch() {
  policyGeneration++;
  policySearch.value = null;
}
watch([entryText, () => props.conversationId], clearPolicySearch, { flush: "sync" });
watch(entryText, () => {
  entryNotice.value = "";
  routingResult.value = null;
  routingClarification.value = null;
}, { flush: "sync" });
let routingAttempt: { text: string; key: string; mode: ThinkingMode; complete: boolean } | null = null;
const routingChoices = computed<BusinessType[]>(() => {
  const result = routingResult.value;
  const choices = result?.second ? [result.business, result.second] : result?.candidates || [];
  return choices.filter((id: BusinessType) => businessIds.includes(id));
});
const loading = ref(false),
  writing = ref(false),
  busy = computed(() => loading.value || writing.value),
  requiresReload = ref(false),
  writeBlocked = computed(() => busy.value || requiresReload.value),
  error = ref(""),
  content = ref(""),
  picked = ref<BusinessType | null>(null);
// 能力可能晚于组件到达，默认项按当前能力实时计算；用户点选后以点选为准。
const business = computed<BusinessType | null>(() =>
  picked.value && canStart(picked.value)
    ? picked.value
    : (businessIds.find(canStart) ?? null),
);
const forgetArmed = ref(false);
const target = ref(""),
  effective = ref(""),
  department = ref(""),
  jobRole = ref("");
let alive = true;
let conversationGeneration = 0;
let loadGeneration = 0;
let activeLoadToken = 0;
const reloadEpoch = ref(0);
let childRequestedReload = false;
let turnAttempt: { signature: string; mode: ThinkingMode; body: any } | null = null;
let runAttempt: { sid: string; turnKey: string; version: number; mode: ThinkingMode } | null = null;
const turnUncertain = ref(false);
const proposalUncertain = ref(false);
type ConfirmationAttempt = {
  sid: string; digest: string;
  body: { confirmation_key: string; expected_version: number; revision: number; proposal_digest: string };
  cid?: string;
};
const pendingConfirmation = ref<ConfirmationAttempt>();
const pendingActionReason = computed(() => pendingConfirmation.value ? '请先核对原确认的提交结果。'
  : proposalUncertain.value ? '请先按原操作核对办理单结果。' : '');
const pendingWriteReason = computed(() => pendingActionReason.value ||
  (turnUncertain.value ? '请先核对上轮写入结果。' : '') ||
  (restoreAttempt.value ? '请先核对上次还原结果。' : ''));
const writeReason = computed(() => busy.value ? '当前操作正在处理，请稍候。'
  : requiresReload.value ? '请先重新读取并核对当前会话。' : '');
const turnReason = (text: string) => writeReason.value ||
  (pendingConfirmation.value && !pendingConfirmation.value.cid ? '请先核对原确认结果。' : '') ||
  (proposalUncertain.value ? '请先核对原办理单结果。' : '') ||
  (restoreAttempt.value ? '请先按原目标核对上次还原结果。' : '') ||
  (successorRecoveryPending.value ? '请先核对原提交或放弃结果。' : '') ||
  (turnUncertain.value && turnAttempt?.signature !== JSON.stringify([current.value?.id, text]) ? '上轮写入结果未核实，请恢复原文字后按原操作核对。' : '') ||
  (!text.trim() ? '请先输入本轮需求。' : '');
const turnBlockedReason = computed(() => turnReason(content.value));
let proposalAttempt: { signature: string; body: any } | null = null;
let creationAttempt: {
  signature: string; createKey: string; turnKeys: string[]; turns: readonly EntryTurn[];
  sid?: string; initialVersion?: number;
} | null = null;
const entryRecovery = ref<{ sid?: string }>();
let entryGeneration = 0;
function clearProcurementEntryState({ item = '', refusal = [] as string[] } = {}) {
  entryGeneration++;
  entryPending.value = [];
  refusedIntake.value = refusal;
  inquiryItem.value = item;
  entryNotice.value = '';
  entryMode = undefined;
  entryAskType = undefined;
  entryStart = null;
  creationAttempt = null;
  entryRecovery.value = undefined;
}
function selectInquiryItem(item: string) {
  if (!entryStart && item !== inquiryItem.value) clearProcurementEntryState({ item });
}
watch(modelAvailable, () => {
  // Model mode can invalidate interpretation, not a dispatched bootstrap.
  if (!entryStart) clearProcurementEntryState();
}, { flush: 'sync' });
const root = "/v1/assistant/conversations";
const fieldLabels: Record<string, string> = {
  target_person_id: "目标人员",
  text: "办理说明",
  proposed_effective_at: "拟生效时间",
  departure_type: "离职原因",
  target_department_id: "目标部门",
  target_job_role: "目标岗位",
  purpose: "采购用途",
  expected_total_cents: "确认金额",
  department_id: "所属部门",
  lines: "商品明细",
  assignee_ids: "使用人员",
  target_person_ids: "目标人员",
  today: "办理日期",
  facts: "已明确事实",
  procurement: "关联采购",
  trusted_observation: "可信观察或制度依据",
  revision_of: "原申请后继",
};
const eventLabels: Record<string, string> = {
  turn_saved: "需求已保存",
  proposal_created: "方案版本已保存",
  procurement_previewed: "采购范围核验与完整预演已完成",
  onboarding_previewed: "HR 与岗位依据核验、原入职预演已完成",
  onboarding_batch_created: "已建立逐人办理批次与整单需求关联",
  proposal_confirmed: "已确认指定方案",
  submitted: "已关联原业务申请",
  model_requested: "已请求模型理解（结果待校验）",
  query_requested: "已开始授权查询",
  query_observed: "已取得授权查询结果",
  query_failed: "查询未完成或无权限",
  assistant_completed: "候选建议已校验",
  assistant_waiting: "等待补充或结构化办理",
};
const toolLabels: Record<string, string> = {
  people: "人员范围",
  templates: "岗位模板",
  policies: "现行制度",
  catalog: "商品目录",
  quote: "供应方报价",
  licenses: "可复用许可",
  assets: "授权资产",
  requests: "可见申请",
  request_status: "申请状态",
  receipts: "执行回执状态",
  personnel_context: "人员盘点、岗位与交接资格",
};
const runStates: Record<string, string> = {
  running: "正在查证",
  completed: "查证完成",
  waiting: "等待处理",
  stale: "需求已更新",
};
const reasons: Record<string, string> = {
  assistant_candidate_evidence_mismatch: "商品、数量、使用人或报价依据不一致，请核对需求并重新查证。",
  assistant_fact_reference_invalid: "事实引用字段与来源不匹配，请保存新轮次重新查证。",
  model_budget_not_authorized: "尚未授权模型调用预算，可继续结构化办理。",
  model_not_enabled: "未配置模型，本轮没有查证。",
  model_not_configured: "未配置模型，本轮没有查证。",
  model_pricing_not_configured: "未配置模型（缺少费用标准），本轮没有查证。",
  model_or_tool_unavailable: "模型或查询服务暂时不可用，请保存新轮次后重试。",
  model_protocol_invalid: "模型这一步的输出没有通过校验，本轮没有采纳。",
  assistant_query_denied: "当前身份无权读取该查证来源。",
  assistant_repeated_query_stopped: "查询重复，已停止本轮查证。",
  assistant_evidence_changed_or_unavailable:
    "查证依据已变化、过期或当前不可读取。",
  assistant_untrusted_instruction_blocked:
    "输入或资料含有不可信指令，已停止查证。",
};
const evidenceFields: Record<string, string> = {
  person_id: "人员编号",
  display_name: "姓名",
  department_id: "部门",
  job_role: "岗位",
  template_version: "模板版本",
  version: "版本",
  repo_id: "代码仓库",
  project_id: "项目",
  permission: "权限",
  item_id: "商品编号",
  name: "商品",
  vendor: "供应方",
  unit_price_cents: "单价",
  total_cents: "金额",
  currency: "币种",
  quantity: "数量",
  available: "可用席位",
  order_id: "来源订单",
  request_id: "申请编号",
  status: "状态",
  quote_id: "报价编号",
  citation: "制度引用",
  quote: "制度原文",
  chunk_id: "原文定位",
  char_start: "起始位置",
  char_end: "结束位置",
  snapshot_id: "盘点编号",
  updated_at: "更新时间",
  systems: "各系统盘点状态",
  step_id: "执行步骤",
  outcome_unknown: "结果待核对",
  replayed: "原键恢复",
};
function evidenceRows(data: Record<string, unknown>) {
  return Object.entries(data).filter(([key]) => evidenceFields[key]);
}
function time(value: string) {
  return new Date(value).toLocaleString("zh-CN", { hour12: false, timeZone: "Asia/Shanghai" });
}
function clock(value?: string) {
  return value
    ? new Date(value).toLocaleString("zh-CN", {
        hour12: false,
        timeZone: "Asia/Shanghai",
        month: "numeric",
        day: "numeric",
        hour: "2-digit",
        minute: "2-digit",
      })
    : "";
}
function canStart(id: BusinessType) {
  return props.capabilities.businesses?.[id]?.can_start === true;
}
function valueLabel(key: string, value: any): string {
  if (value === null || value === undefined) return "未知或尚未提供";
  if (key.endsWith("_cents") && typeof value === "number") return money(value);
  if (key === "proposed_effective_at") return time(value);
  if (key === "departure_type")
    return (
      (
        {
          resignation: "主动离职",
          termination: "终止雇佣",
          contract_end: "合同到期",
        } as Record<string, string>
      )[value] || value
    );
  if (Array.isArray(value))
    return value.length
      ? value
          .map((v) =>
            typeof v === "object"
              ? Object.entries(v)
                  .map(([k, x]) => (fieldLabels[k] || k) + "：" + String(x))
                  .join("，")
              : String(v),
          )
          .join("；")
      : "尚未指定";
  if (typeof value === "object") return JSON.stringify(value);
  return String(value);
}
const displayFields = computed(() =>
  Object.entries(proposal.value?.request || {}).filter(
    ([key, value]) =>
      fieldLabels[key] &&
      value !== null &&
      !(current.value?.business_type === "onboarding" && proposal.value?.preview.onboarding && ["facts", "today", "procurement", "text"].includes(key)) &&
      !(
        current.value?.business_type === "procurement" &&
        [
          "lines",
          "assignee_ids",
          "text",
          "today",
          "expected_total_cents",
        ].includes(key)
      ),
  ),
);
const proposalSubmitted = computed(() =>
  current.value?.submissions.some(
    (s: any) => s.proposal_digest === proposal.value?.proposal_digest,
  ),
);
const scroller = ref<HTMLElement | null>(null);
// 读完后定位到最新内容：已提交时是办理进度，否则是最新一条消息；它后面的内容不满一屏时贴着输入框。
// 办理表单是异步加载的，内容高度变化时重新定位；用户自己滚动之后不再干预。
let pinned = true;
let watcher: ResizeObserver | undefined;
function settle() {
  const box = scroller.value;
  const target = box?.querySelector<HTMLElement>("[data-latest]");
  if (!box || !target || !pinned) return;
  box.scrollTop +=
    target.getBoundingClientRect().top - box.getBoundingClientRect().top - 12;
}
function release() {
  pinned = false;
}
function latest(index: number) {
  return !current.value.submissions.length && index === thread.value.length - 1
    ? ""
    : undefined;
}
const pane = ref<HTMLElement | null>(null);
const draftTarget = ref<HTMLElement | null>(null);
const paneView = ref<'draft' | 'proposal'>('draft');
const paneOpen = ref(false);
const purchaseWithdrawn = computed(() => current.value?.business_type === 'procurement' &&
  current.value.requirement_state?.intent === 'withdrawn' && !selectedUnfinished.value);
const paneVisible = computed(() => !!current.value && paneOpen.value);
const isPersonnel = computed(() => ['offboarding', 'role_change'].includes(current.value?.business_type));
const showingProposal = computed(() => paneView.value === 'proposal' && !!proposal.value);
let returnFocus: HTMLElement | null = null;
let chatScroll = 0;
function openPane(view: 'draft' | 'proposal', event?: MouseEvent) {
  if (!paneOpen.value) {
    returnFocus = event?.currentTarget as HTMLElement ||
      (document.activeElement instanceof HTMLElement ? document.activeElement : null);
    chatScroll = scroller.value?.scrollTop ?? 0;
  }
  paneView.value = view;
  paneOpen.value = true;
  if (event || window.matchMedia?.('(max-width: 1000px)').matches) {
    void nextTick(() => pane.value?.querySelector<HTMLElement>('.pane-heading')?.focus({ preventScroll: true }));
  }
}
function closePane() {
  paneOpen.value = false;
  pinned = false;
  void nextTick(() => {
    if (scroller.value) scroller.value.scrollTop = chatScroll;
    const fallback = scroller.value?.querySelector<HTMLElement>('[data-testid="assistant-open-draft"]');
    (returnFocus?.isConnected && returnFocus !== document.body ? returnFocus : fallback)?.focus({ preventScroll: true });
  });
}
function showSheet(event: MouseEvent) {
  openPane('proposal', event);
}
const childDraftSignal = ref(false);
const procurementDraftDirty = ref(false);
watch(purchaseWithdrawn, withdrawn => {
  if (!withdrawn) return;
  childDraftSignal.value = false;
  procurementDraftDirty.value = false;
  if (paneView.value === 'draft') paneOpen.value = false;
});
function onDraftAvailable(available: boolean) {
  childDraftSignal.value = available;
  if (available && !proposal.value) openPane('draft');
}
watch(() => proposal.value && `${proposal.value.revision}:${proposal.value.proposal_digest}`, (identity) => {
  if (identity) openPane('proposal');
});
const personnelRunDraft = computed(() => assistantRun.value?.result?.decision?.personnel_draft?.request);
const runReason = computed(() => assistantRun.value?.result?.reason || assistantRun.value?.reason);
watch([
  () => assistantRun.value?.turn_key,
  () => assistantRun.value?.status,
  runReason,
  personnelRunDraft,
  reloadEpoch,
], () => {
  const run = assistantRun.value;
  if (!isPersonnel.value || !run || run.status === 'stale') return;
  const draft = personnelRunDraft.value;
  if (draft) {
    target.value = draft.target_person_id || '';
    const date = new Date(draft.proposed_effective_at);
    effective.value = Number.isNaN(date.valueOf()) ? '' : new Date(date.valueOf() - date.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
    department.value = draft.target_department_id || '';
    jobRole.value = draft.target_job_role || '';
  }
  if (draft || run.status === 'waiting' || runReason.value) openPane('draft');
});
function resetPane() {
  paneOpen.value = false;
  childDraftSignal.value = false;
  procurementDraftDirty.value = false;
  returnFocus = null;
  chatScroll = 0;
  target.value = effective.value = department.value = jobRole.value = '';
}
function sessionTitle(item: any) {
  return item.id === current.value?.id && current.value?.turns.length
    ? title.value
    : labels[item.business_type as BusinessType];
}
function sessionMeta(item: any) {
  const rounds = item.version ? "已保存 " + item.version + " 轮" : "尚未填写需求";
  return sessionTitle(item) === labels[item.business_type as BusinessType]
    ? rounds
    : labels[item.business_type as BusinessType] + "，" + rounds;
}
const title = computed(() => {
  const first = current.value?.turns[0]?.content;
  if (first) return String(first).split("\n")[0];
  if (current.value) return labels[current.value.business_type as BusinessType];
  return props.conversationId ? "办事助手" : "新办理";
});
const lastTurn = computed(() => activeTurns.value.at(-1));
const seatAftercareIntent = computed(() => {
  if (current.value?.business_type !== 'procurement' || !current.value.submissions?.length) return undefined;
  const intent = lastTurn.value?.seat_aftercare?.intent;
  return intent === 'seat_rebind' || intent === 'seat_refund' ? intent : undefined;
});
watch(seatAftercareIntent, (intent) => {
  if (intent === 'seat_refund' && paneView.value === 'draft' && paneOpen.value) {
    paneOpen.value = false;
  }
});
type RestoreTarget = { turn_key: string } | { initial: true };
type RestoreOption = { target: RestoreTarget; version: number };
const restoreOptions = computed<RestoreOption[]>(() => {
  const view = current.value;
  return view?.business_type === 'procurement' && !view.submissions.length &&
    Array.isArray(view.restore_targets) ? view.restore_targets : [];
});
const historicalTargets = computed(() => restoreOptions.value.filter(row => 'turn_key' in row.target));
const initialTarget = computed(() => restoreOptions.value.find(row => 'initial' in row.target)?.target);
const undoTarget = computed<RestoreTarget | null>(() => restoreOptions.value.length ? current.value.undo_restore_target : null);
const selectedRestoreKey = ref('');
const selectedRestoreTarget = computed(() => historicalTargets.value.find(row => 'turn_key' in row.target && row.target.turn_key === selectedRestoreKey.value)?.target);
const restoreNativeBlock = (target?: RestoreTarget | null) => writeReason.value || pendingActionReason.value ||
  (turnUncertain.value || successorRecoveryPending.value ? '请先核对原操作结果。' : '') ||
  (!target ? '请先选择要还原的历史版本。' : '');
const restoreTargetBlocked = (target?: RestoreTarget | null) => !!restoreAttempt.value &&
  JSON.stringify(restoreAttempt.value.body.target) !== JSON.stringify(target);
const restoreBlock = (target?: RestoreTarget | null) => restoreNativeBlock(target) ||
  (restoreTargetBlocked(target) ? '请先按原目标核对上次还原结果。' : '');
const restoredNotice = ref(false);
const restoreAttempt = ref<{ sid: string; key: string; body: { expected_version: number; target: RestoreTarget } }>();
let restoreVersionFloor: number | undefined;
async function restoreDraft(target?: RestoreTarget | null) {
  if (restoreBlock(target) || !target || !restoreOptions.value.length) return;
  await run(async () => {
    const sid = current.value.id;
    const convGen = conversationGeneration;
    const version = current.value.version;
    const stillHere = () => alive && convGen === conversationGeneration && props.conversationId === sid && current.value?.id === sid;
    restoreAttempt.value ??= { sid, key: crypto.randomUUID(), body: { expected_version: version, target } };
    const pending = restoreAttempt.value;
    let receipt;
    try {
      receipt = await scopedWrite(root + '/' + sid + '/procurement-draft/restore', pending.body, 'conversation', pending.key);
    } catch (e) {
      if (stillHere() && e instanceof ScopedWriteError && classifyAssistantError(e.error, e.context).kind !== 'uncertain')
        restoreAttempt.value = undefined;
      throw e;
    }
    if (!stillHere() || pending !== restoreAttempt.value) return;
    restoreAttempt.value = undefined;
    // The receipt belongs to the operation, not necessarily to the current view.
    restoreVersionFloor = Math.max(current.value.version, Number.isSafeInteger(receipt?.version) ? receipt.version : version + 1);
    requiresReload.value = true;
    selectedRestoreKey.value = '';
    selectedUnfinished.value = null;
    rejectedPreview.value = undefined;
    rejectedRevision.value = null;
    turnAttempt = null;
    proposalAttempt = null;
    content.value = '';
    await load();
    if (stillHere() && !requiresReload.value) restoredNotice.value = true;
  });
}
const successorRequest = ref<{ kind: 'approval'; id: string }>();
const successorNotice = ref('');
const successorWorkspacePending = ref(false);
const successorSubmissionUnknown = ref(false);
const discardAttempt = ref<{ key: string; body: { expected_version: number; draft_turn_key: string } }>();
const successorRecoveryPending = computed(() => !!discardAttempt.value || successorWorkspacePending.value || successorSubmissionUnknown.value);
const successorRecoveryBlocked = computed(() => successorRecoveryPending.value || !!successorRequest.value);
function approvalRef(value: any): { kind: 'approval'; id: string } | undefined {
  return value?.kind === 'approval' && typeof value.id === 'string' && value.id.trim() ? value : undefined;
}
async function discardSuccessor() {
  const draft = activeSuccessor.value;
  const pendingDiscard = discardAttempt.value;
  if (!draft && !pendingDiscard) return;
  await run(async () => {
    const sid: string = current.value.id, version: number = current.value.version;
    const convGen = conversationGeneration, credential = token.value;
    const base = root + '/' + sid;
    const stillHere = () => alive && convGen === conversationGeneration && credential === token.value &&
      current.value?.id === sid && props.conversationId === sid;
    if (!pendingDiscard) {
      successorNotice.value = '';
      successorRequest.value = undefined;
      successorWorkspacePending.value = false;
      // Check the same persisted workbench attempt before any discard write.
      const identity = await props.api('/v1/approval-requests/identity');
      if (!stillHere()) return;
      const slot = workspaceAttemptSlot(identity?.tenant, identity?.id, sid);
      if (!slot) throw new Error('无法核对原提交所属的身份和会话。');
      const pending = readWorkspaceAttempt(slot);
      if (pending) {
        successorWorkspacePending.value = true;
        try {
          const receipt = await write(procurementWorkspacePath(sid) + '/submit/lookup', pending.body, pending.key);
          if (!stillHere()) return;
          successorRequest.value = approvalRef(receipt?.request_ref);
          successorNotice.value = successorRequest.value ? '已查到原提交，未放弃草稿。' : '原提交尚未核实，未放弃草稿。';
        } catch (e) {
          if (!stillHere()) return;
          if (e instanceof ApiError && e.status === 404 && e.code === 'assistant_procurement_workspace_submit_not_committed') {
            successorNotice.value = '尚未查到原提交。请到采购工作台处理原尝试；记录已保留。';
            return;
          }
          throw e;
        }
        return;
      }
      // Only the proposal bound to this draft can establish its prior submission.
      const revision = draft.proposal_revision;
      const checkedProposal = revision == null ? null : proposal.value?.revision === revision ? proposal.value :
        await props.api(base + '/proposals/' + revision);
      if (!stillHere()) return;
      const cid = checkedProposal?.confirmation_id;
      if (cid) {
        successorSubmissionUnknown.value = true;
        try {
          const receipt = await props.api(base + '/submissions/' + encodeURIComponent(cid));
          if (!stillHere()) return;
          successorRequest.value = approvalRef(receipt?.request_ref);
          successorSubmissionUnknown.value = !successorRequest.value;
          successorNotice.value = successorRequest.value ? '已查到原提交，未放弃草稿。' : '原提交尚未核实，未放弃草稿。';
          return;
        } catch (e) {
          if (!stillHere()) return;
          if (!(e instanceof ApiError && e.status === 404 && e.code === 'assistant_submission_not_committed')) throw e;
        }
      }
      if (!stillHere() || current.value.version !== version || activeSuccessor.value?.draft_turn_key !== draft.draft_turn_key) return;
      successorSubmissionUnknown.value = false;
    }
    const attempt = discardAttempt.value ??= {
      key: crypto.randomUUID(), body: { expected_version: version, draft_turn_key: draft.draft_turn_key },
    };
    try {
      const receipt = await write(base + '/procurement-successor-draft/discard', attempt.body, attempt.key);
      if (!stillHere()) return;
      if (!Number.isSafeInteger(receipt?.version) || receipt.version <= attempt.body.expected_version || !receipt.turn_key) {
        successorNotice.value = '放弃结果待核对，可重试同一次操作。';
        return;
      }
      discardAttempt.value = undefined;
      restoreVersionFloor = Math.max(version, receipt.version);
      current.value = { ...current.value, active_successor: null,
        successor_discarded_since_version: Math.max(successorBoundary.value, receipt.version) };
      clearSuccessorEditor();
      requiresReload.value = true;
      await load();
      if (stillHere()) successorNotice.value = '已放弃本会话修订草稿，原申请未改动。';
    } catch (e) {
      if (!stillHere()) return;
      if (e instanceof ConversationReadBehind) throw e;
      const context = { scope: 'conversation', expectedVersion: attempt.body.expected_version } as const;
      const kind = classifyAssistantError(e, context).kind;
      if (kind !== 'uncertain') discardAttempt.value = undefined;
      if (e instanceof ApiError && e.code === 'assistant_successor_already_submitted') {
        successorRequest.value = approvalRef(e.recovery?.request_ref);
        successorNotice.value = '该修订已正式办理，未放弃草稿。';
        clearSuccessorEditor();
        requiresReload.value = true;
        await load();
        return;
      }
      throw new ScopedWriteError(e, context);
    }
  });
}
function clearSuccessorEditor() {
  selectedUnfinished.value = null;
  proposal.value = null;
  savedWorkspace.value = null;
  rejectedPreview.value = undefined;
  rejectedRevision.value = null;
  turnAttempt = null;
  proposalAttempt = null;
  assistantRun.value = null;
  content.value = '';
  resetPane();
}
function procurementReply(turn: any): string {
  return current.value?.business_type === 'procurement' && typeof turn?.procurement_reply === 'string'
    ? turn.procurement_reply : '';
}
const procurementAppendQuestion = computed(() => {
  const turn = lastTurn.value;
  return turn?.version === current.value?.version && turn?.append_item_question
    ? procurementReply(turn) : '';
});
const revisionDraft = computed(() => {
  if (successorReadOnly.value) return null;
  const draft = activeSuccessor.value;
  if (!draft) return lastTurn.value?.revision_draft || null;
  const anchor = activeTurns.value.find((turn: any) => turn.turn_key === draft.draft_turn_key);
  return anchor?.revision_draft?.parent_id === draft.source_request_id ? anchor.revision_draft : null;
});
const restartQuantity = ref<number | ''>('');
const restartSource = computed(() => {
  const ids = new Set<string>();
  for (const submission of current.value?.submissions ?? []) {
    const ref = approvalRef(submission.request_ref);
    if (ref) ids.add(ref.id);
  }
  return ids.size === 1 ? ids.values().next().value : undefined;
});
function restartSuccessor() {
  const quantity = restartQuantity.value;
  if (!successorReadOnly.value || !restartSource.value || typeof quantity !== 'number' ||
      !Number.isInteger(quantity) || quantity < 1 || quantity > 10) return;
  return send(`改成 ${quantity} 席`);
}
watch(() => [current.value?.id, successorBoundary.value], () => { restartQuantity.value = ''; });
watch(() => revisionDraft.value && [lastTurn.value?.turn_key, revisionDraft.value.parent_id, revisionDraft.value.target_quantity].join(':'), (revision) => {
  if (revision) openPane('draft');
});
watch([procurementRunFailed, () => assistantRun.value?.turn_key, reloadEpoch], ([failed]) => {
  if (current.value?.business_type === 'procurement' && failed) openPane('draft');
});
// 与原“查证本轮需求”的可用条件一致：最新一轮就是当前会话版本。
const canInvestigate = computed(
  () => !successorReadOnly.value && !successorRecoveryBlocked.value &&
    !!lastTurn.value && !seatAftercareIntent.value && lastTurn.value.version === current.value.version &&
    lastTurn.value.version > activeSinceVersion.value && !procurementReply(lastTurn.value),
);
const investigateReason = computed(() => writeReason.value || pendingActionReason.value ||
  (turnUncertain.value || successorRecoveryBlocked.value ? '请先核对原操作结果。' : '') ||
  (successorReadOnly.value ? '当前修订分支只读。' : '') ||
  (seatAftercareIntent.value ? '请在当前售后表单继续办理。' : '') ||
  (lastTurn.value && procurementReply(lastTurn.value) ? '本轮已经答复。' : '') ||
  (!canInvestigate.value ? '请先保存最新一轮需求。' : ''));
const latestInvestigated = computed(
  () =>
    !!lastTurn.value &&
    current.value?.latest_run?.turn_key === lastTurn.value.turn_key,
);
// 生成办理单会保存新的一轮，服务端随即把上一次查证标成过期。此时当前方案仍然有效，
// 不能再提示“重新查证”；用户另发新需求时方案会失效，仍走原来的过期提示。
const sheetAfterRun = computed(
  () => assistantRun.value?.status === "stale" && !!proposal.value?.available,
);
// 最新查证显示正文，历史轮次只显示服务端保存的结论句。
const thread = computed(() => {
  const key = current.value?.latest_run?.turn_key;
  const entries: (
    | { kind: "turn"; key: string; turn: any }
    | { kind: "run"; key: string }
    | { kind: "summary"; key: string; summary: string }
    | { kind: "consultation"; key: string; inquiry: ProcurementInquiryResult; message?: string }
  )[] = [];
  const consultation = current.value?.business_type === 'procurement' &&
    current.value.id === props.conversationId && readyConsultation.value?.sid === current.value.id
    ? readyConsultation.value : undefined;
  let placed = false;
  for (const turn of current.value?.turns ?? []) {
    entries.push({ kind: "turn", key: turn.turn_key, turn });
    const reply = procurementReply(turn);
    if (reply) entries.push({ kind: 'summary', key: 'reply:' + turn.turn_key, summary: reply });
    if (assistantRun.value && turn.turn_key === key && (!reply || assistantRun.value.status === 'stale')) {
      entries.push({ kind: "run", key: "run:" + key });
      placed = true;
    } else if (reply && turn.turn_key === (key ?? assistantRun.value?.turn_key)) {
      placed = true;
    } else if (!reply && turn.turn_key !== key) {
      const summary = current.value?.summaries?.find(
        (s: any) => s.turn_key === turn.turn_key,
      );
      if (summary)
        entries.push({ kind: "summary", key: "summary:" + turn.turn_key, summary: summary.summary });
    }
    if (consultation && consultation.turnKey === turn.turn_key) {
      entries.push({ kind: 'consultation', key: 'consultation:' + turn.turn_key,
        inquiry: consultation.inquiry, message: consultation.message === reply ? undefined : consultation.message });
    }
  }
  if (assistantRun.value && !placed) entries.push({ kind: "run", key: "run" });
  return entries;
});
const sheetTitles: Record<BusinessType, string> = {
  onboarding: "入职办理单",
  procurement: "软件采购办理单",
  offboarding: "离职交接办理单",
  role_change: "岗位与权限变更办理单",
};
const sheetState = computed(() => {
  const p = proposal.value;
  if (!p) return null;
  if (proposalSubmitted.value) return { tone: "ok", text: "已提交" };
  if (p.confirmation_id) return { tone: "need", text: "已确认，尚未提交" };
  if (p.available) return { tone: "need", text: "待你确认" };
  return { tone: "off", text: "已失效" };
});
const procurementConfirmation = computed(() =>
  current.value?.business_type === 'procurement' && proposal.value && !proposalSubmitted.value &&
  current.value.current_revision === proposal.value.revision && proposal.value.available ? proposal.value : null);
const confirmReason = computed(() => writeReason.value ||
  (pendingConfirmation.value ? '请先核对原确认的提交结果。' : '') ||
  (turnUncertain.value || proposalUncertain.value || successorRecoveryBlocked.value ? '请先核对原操作结果。' : '') ||
  (successorReadOnly.value ? '当前修订分支只读。' : '') ||
  (seatAftercareIntent.value ? '请在当前售后表单继续办理。' : '') ||
  (successorBoundary.value > 0 && activeSuccessor.value?.proposal_revision !== proposal.value?.revision ? '请重新预演当前修订。' : '') ||
  (proposalRejection.value ? '请核对原单并生成新方案。' : '') ||
  [content.value.trim() ? '有未发送文字，请先发送或清空输入。' : '',
   procurementDraftDirty.value ? '右栏有未保存的改动，请保存或放弃改动，再重新预演。' : ''].filter(Boolean).join(''));
// 采购的关口由预演结果里的高额标记决定；其他业务的关口不在方案里，只能如实写“沿原流程”。
const gates = computed(() => {
  const manifest = proposal.value?.preview?.manifest;
  if (current.value?.business_type === "procurement" && manifest)
    return manifest.high_amount
      ? [
          { role: "部门主管", note: "确认业务必要性" },
          { role: "财务", note: "主管后独立财务复核" },
        ]
      : [{ role: "部门主管", note: "合格主管审批" }];
  return [{ role: "后续审批", note: "沿原流程关口办理" }];
});
const submittedRef = computed(
  () =>
    current.value?.submissions.find(
      (s: any) => s.proposal_digest === proposal.value?.proposal_digest,
    )?.request_ref,
);
function requestHref(ref: { kind: string; id: string }) {
  return ref.kind === "personnel"
    ? "#/workspace/personnel/" + ref.id
    : "#/workspace/requests/" + ref.id;
}
function write(path: string, body: any, key?: string, api = props.api) {
  return api(path, {
    method: "POST",
    headers: key ? { "Idempotency-Key": key } : {},
    body: JSON.stringify(body),
  });
}
const rejectedRevision = ref<{digest: string; message: string; target?: string} | null>(null);
const rejectedPreview = ref<{target: string; reason: string}>();
let conflictVersionFloor: number | undefined;
function previewConflict(failure: unknown, context?: AssistantErrorContext) {
  if (context) handleRunError(failure, conversationGeneration, context);
  // New callers may report a classified version conflict; the old target
  // rejection payload was only a local preview block, never version evidence.
  else if (typeof failure === 'string') {
    requiresReload.value = true;
    error.value = assistantErrorMessage('assistant_version_conflict');
  } else if (failure && typeof failure === 'object' && 'target' in failure && typeof failure.target === 'string') {
    rejectedPreview.value = { target: failure.target, reason: assistantErrorMessage('procurement_revision_target_exceeds_paid_license') };
    invalidateProposal();
  }
}
function invalidateProposal() {
  if (proposal.value && !proposalSubmitted.value) {
    staleProposalDigest.value = proposal.value.proposal_digest;
    proposal.value = { ...proposal.value, available: false };
  }
}
const staleProposalDigest = ref<string>();
class ConversationReadBehind extends Error {}
class SavedTurnReadError {
  constructor(readonly cause: unknown) {}
}
class ScopedWriteError {
  constructor(readonly error: unknown, readonly context: AssistantErrorContext, readonly savedTurn = false) {}
}
async function scopedWrite(path: string, body: any, scope: AssistantErrorContext['scope'], key?: string, savedTurn = false) {
  try {
    return await write(path, body, key);
  } catch (error) {
    throw new ScopedWriteError(error, { scope, expectedVersion: body.expected_version }, savedTurn);
  }
}
const proposalRejection = computed(() => proposal.value && rejectedRevision.value?.digest === proposal.value.proposal_digest ? rejectedRevision.value : null);
function clearPrivateView() {
  rejectedPreview.value = undefined;
  rejectedRevision.value = null;
  current.value = null;
  assistantRun.value = null;
  proposal.value = null;
  procurementResults.value = [];
  events.value = [];
  unfinishedItems.value = [];
  selectedUnfinished.value = null;
  resetPane();
  items.value = [];
  modelState.value = null;
  supportsThinkingMode.value = undefined;
  resetEntryView();
}
function syncConversationVersion(
  conversationId: string,
  version: number | undefined,
  revision?: number | null,
  generation = conversationGeneration,
) {
  if (!alive || generation !== conversationGeneration) return false;
  if (typeof version !== "number" || !Number.isFinite(version)) return false;
  if (props.conversationId && props.conversationId !== conversationId) return false;
  let advanced = false;
  if (current.value && current.value.id === conversationId) {
    const prevVersion =
      typeof current.value.version === "number" ? current.value.version : -1;
    if (version > prevVersion) {
      const nextCurrent: any = { ...current.value, version };
      nextCurrent.current_revision = revision ?? null;
      if (
        revision == null ||
        (typeof revision === "number" && proposal.value?.revision !== revision)
      ) {
        proposal.value = null;
      }
      current.value = nextCurrent;
      advanced = true;
    } else if (
      version === prevVersion &&
      revision !== undefined &&
      current.value.current_revision !== revision
    ) {
      current.value = { ...current.value, current_revision: revision };
    }
  }
  if (items.value.length) {
    items.value = items.value.map((item: any) =>
      item.id === conversationId &&
      typeof item.version === "number" &&
      version > item.version
        ? { ...item, version, current_revision: revision ?? null }
        : item,
    );
  }
  return advanced;
}
function onChildVersionSynced(payload: {
  conversationId: string;
  version: number;
  revision?: number | null;
}) {
  syncConversationVersion(
    payload.conversationId,
    payload.version,
    payload.revision,
  );
}
function handleRunError(failure: unknown, convGen: number, fallback: AssistantErrorContext = { scope: 'standalone' }) {
  if (!alive || convGen !== conversationGeneration) return;
  const scoped = failure instanceof ScopedWriteError ? failure : undefined;
  const read = failure instanceof SavedTurnReadError ? failure : undefined;
  const e = scoped ? scoped.error : read ? read.cause : failure;
  if (e instanceof ConversationReadBehind) {
    error.value = '尚未读取到最新会话，请重新读取。';
    return;
  }
  const context = scoped?.context ?? fallback;
  const result = classifyAssistantError(e, context);
  const apiErr = e && typeof e === 'object' ? e as Partial<ApiError> & { current_version?: number } : undefined;
  if (result.kind === 'private-view') {
    clearPrivateView();
  } else if (result.kind === 'version-conflict') {
    const current = apiErr?.currentVersion ?? apiErr?.current_version ?? apiErr?.recovery?.current_version;
    if (Number.isSafeInteger(current)) conflictVersionFloor = Math.max(current!, conflictVersionFloor ?? 0);
    requiresReload.value = true;
  } else if (result.kind === 'stale') {
    const request = proposal.value?.request;
    const code = apiErr?.code;
    const reason = code === 'procurement_payment_changed' ? '原单付款状态已变化'
      : code === 'procurement_revision_target_exceeds_paid_license' ? '目标超过原单已付许可数量'
      : code === 'procurement_paid_item_requires_original_license_reuse' ? '已付商品须复用原订单许可' : '';
    if (request?.revision_of && reason && context.scope !== 'standalone') {
      const targets = request.lines.map((line: { item_id: string; quantity: number }) => line.item_id + ' ' + line.quantity + ' 席').join('、');
      const message = '修订未提交：' + reason + '。保留目标：' + targets + '。请重新核对原单后生成新方案。';
      rejectedRevision.value = { digest: proposal.value.proposal_digest, message,
        target: code === 'procurement_revision_target_exceeds_paid_license' ? JSON.stringify([request.revision_of, request.lines.map((l: any) => [l.item_id, l.quantity])]) : undefined };
      invalidateProposal();
      error.value = message;
      return;
    }
    if (['conversation', 'proposal', 'submission'].includes(context.scope) && !apiErr?.code?.startsWith('assistant_followup_')) {
      invalidateProposal();
    }
  }
  error.value = (read ? '本轮已保存，但重读失败。' : scoped?.savedTurn ? '本轮已保存，但查证未完成。' : '') + result.message;
}
async function runLoad(force = false) {
  if (!force && busy.value) return;
  const convGen = conversationGeneration;
  const loadToken = ++activeLoadToken;
  loading.value = true;
  error.value = "";
  try {
    await load();
  } catch (e) {
    handleRunError(e, convGen);
    // Preserve the fixed browser failure hint, never an arbitrary exception message.
    if (alive && convGen === conversationGeneration && e instanceof TypeError && e.message === 'Failed to fetch')
      error.value = '网络连接失败（Failed to fetch），请重新读取。';
  } finally {
    if (alive && loadToken === activeLoadToken) loading.value = false;
  }
}
async function run(action: () => Promise<void>) {
  if (writeBlocked.value) return;
  const convGen = conversationGeneration;
  writing.value = true;
  error.value = "";
  try {
    await action();
  } catch (e) {
    handleRunError(e, convGen);
  } finally {
    if (alive) writing.value = false;
  }
}
async function runChildWrite(action: () => Promise<void>) {
  if (writeBlocked.value || pendingActionReason.value || turnUncertain.value || successorReadOnly.value || successorRecoveryBlocked.value) return;
  const convGen = conversationGeneration;
  writing.value = true;
  childRequestedReload = false;
  try {
    await action();
    if (alive && childRequestedReload && convGen === conversationGeneration) {
      await load();
    }
  } catch (e) {
    handleRunError(e, convGen);
  } finally {
    childRequestedReload = false;
    if (alive) writing.value = false;
  }
}
function handleChildChanged() {
  if (writing.value) {
    childRequestedReload = true;
  } else {
    void runLoad();
  }
}
async function load() {
  if (!alive) return;
  const generation = ++loadGeneration;
  const convGen = conversationGeneration;
  const targetId = props.conversationId;
  const isCurrent = () =>
    alive &&
    generation === loadGeneration &&
    convGen === conversationGeneration &&
    props.conversationId === targetId;
  const list = await props.api(root);
  if (!isCurrent()) return;
  items.value = list.items;
  supportsThinkingMode.value = list.supports_thinking_mode;
  modelState.value = list.assistant_model ?? null;
  if (!targetId) {
    unfinishedItems.value = [];
    selectedUnfinished.value = null;
    return;
  }
  const value = await props.api(root + "/" + targetId);
  if (!isCurrent()) return;
  if (conflictVersionFloor !== undefined && !(value.version >= conflictVersionFloor))
    throw new ConversationReadBehind();
  if (restoreVersionFloor !== undefined && !(value.version >= restoreVersionFloor))
    throw new ConversationReadBehind();
  if (
    current.value &&
    current.value.id === value.id &&
    typeof current.value.version === "number" &&
    typeof value.version === "number" &&
    value.version < current.value.version
  ) {
    return;
  }
  const activity = await props.api(root + "/" + targetId + "/events");
  if (!isCurrent()) return;
  let unfinishedRes: any = null;
  try {
    unfinishedRes = await props.api(root + "/" + targetId + "/unfinished");
  } catch {
    if (isCurrent()) unfinishedItems.value = [];
  }
  if (!isCurrent()) return;
  const tombstone = value.business_type === 'procurement' ? value.successor_discarded_since_version ?? 0 : 0;
  const liveSuccessor = value.active_successor?.draft_version > tombstone ? value.active_successor : null;
  const p = value.current_revision && (!tombstone || liveSuccessor?.proposal_revision === value.current_revision)
    ? await props.api(
        root + "/" + targetId + "/proposals/" + value.current_revision,
      )
    : null;
  if (!isCurrent()) return;
  const restoredRun = value.latest_run
    ? await props.api(
        root + "/" + targetId + "/runs/" + value.latest_run.turn_key,
      )
    : null;
  if (!isCurrent()) return;
  const workspace = value.business_type === 'procurement' && value.requirement_state?.intent && !tombstone
     ? await props.api(procurementWorkspacePath(targetId)) : null;
  if (!isCurrent()) return;
  if (
    current.value &&
    current.value.id === value.id &&
    typeof current.value.version === "number" &&
    typeof value.version === "number" &&
    value.version < current.value.version
  ) {
    return;
  }
  if (value.business_type === 'procurement' && (value.active_since_version ?? 0) !== activeSinceVersion.value) {
    selectedUnfinished.value = null;
    procurementDraftDirty.value = false;
    requiresReload.value = true;
  }
  if (tombstone !== successorBoundary.value) clearSuccessorEditor();
  if (liveSuccessor || tombstone) selectedUnfinished.value = null;
  current.value = value;
  savedWorkspace.value = workspace?.version === value.version ? workspace : null;
  events.value = activity.items;
  unfinishedItems.value = Array.isArray(unfinishedRes?.items)
    ? unfinishedRes.items
    : [];
  if (
    selectedUnfinished.value &&
    !unfinishedItems.value.some(
      (i: any) => i.request_ref?.id === selectedUnfinished.value?.requestId,
    )
  ) {
    selectedUnfinished.value = null;
  }
  const hasReceipt = value.submissions?.some((submission: any) => submission.proposal_digest === p?.proposal_digest);
  proposal.value = p && staleProposalDigest.value && !hasReceipt && p.proposal_digest === staleProposalDigest.value
    ? { ...p, available: false } : p;
  assistantRun.value = restoredRun;
  procurementResults.value = [];
  if (["procurement", "onboarding"].includes(value.business_type)) {
    const details = await Promise.all(
      value.submissions.map((s: any) =>
        props.api("/v1/approval-requests/" + s.request_ref.id),
      ),
    );
    if (isCurrent()) procurementResults.value = details;
  }
  if (!isCurrent()) return;
  restoreVersionFloor = undefined;
  requiresReload.value = false;
  reloadEpoch.value++;
  pinned = true;
  void nextTick(settle);
}
async function create() {
  if (requestsFormalQuote(entryText.value)) return routeEntry();
  const type = business.value;
  if (!type) return;
  if (routingChoices.value.length) return chooseRouting(type);
  if (entryStart) return;
  await run(() => startBusiness(type, entryText.value));
}
type IntakeStart = Readonly<{
  input: ProcurementIntakeInput;
  turns: readonly EntryTurn[];
  itemId?: string;
}>;
async function startBusiness(type: BusinessType, text: string, routingKey?: string, intake?: IntakeStart, entryValid?: () => boolean, consultation?: Pick<ReadyConsultation, 'inquiry' | 'message'>, mode = thinkingMode.value) {
  const signature = JSON.stringify([type, text, routingKey, intake]);
  if (creationAttempt?.signature !== signature) {
    const turns: readonly EntryTurn[] = intake?.turns ?? (text.trim() ? [{ text, mode }] : []);
    creationAttempt = { signature, createKey: crypto.randomUUID(), turnKeys: turns.map(() => crypto.randomUUID()), turns };
  }
  const attempt = creationAttempt;
  const generation = conversationGeneration;
  const valid = () => alive && conversationGeneration === generation && (entryValid?.() ?? true);
  const api = intake ? props.entryApi ?? props.api : props.api;
  // Replay the exact create and bootstrap turns after an uncertain result.
  // Retain the first receipt's version even if a create replay returns the current version.
  const value = await write(root, { business_type: type, ...(intake ? { procurement_intake: intake.input } : {}) }, attempt.createKey, api);
  if (!valid()) return;
  const sid = value?.id;
  if (typeof sid !== 'string' || !sid || !Number.isInteger(value.version) || (attempt.sid && attempt.sid !== sid)) {
    throw new Error('无法确认会话创建结果。');
  }
  attempt.sid = sid;
  attempt.initialVersion ??= value.version as number;
  try {
    let version = attempt.initialVersion;
    for (const [index, turn] of attempt.turns.entries()) {
      const turnKey = attempt.turnKeys[index];
      const saved = await write(root + "/" + sid + "/turns", {
        turn_key: turnKey,
        expected_version: version,
        content: turn.text,
        ...(intake?.itemId ? { facts: { procurement_item_id: intake.itemId } } : {}),
        ...(turn.intakeKey ? { intake_key: turn.intakeKey } : {}),
        ...(routingKey ? { routing_key: routingKey } : {}),
        ...thinkingModeFields(turn.mode),
      }, undefined, api);
      if (!valid()) return;
      if (!Number.isInteger(saved?.version)) throw new Error('无法确认会话消息是否已保存。');
      if (!intake && !(type === 'procurement' && typeof saved.procurement_reply === 'string' && saved.procurement_reply)) await write(root + "/" + sid + "/runs", {
        turn_key: turnKey,
        expected_version: saved.version,
        ...thinkingModeFields(turn.mode),
      });
      if (!valid()) return;
      version = saved.version;
    }
  } catch (e) {
    if (!intake && valid()) emit("select", sid);
    throw e;
  }
  if (valid()) {
    clearProcurementEntryState();
    if (!props.conversationId) entryText.value = '';
    const turnKey = attempt.turnKeys.at(-1);
    if (consultation && turnKey) offerConsultation({ ...consultation, sid, turnKey }, props.api);
    emit("select", sid);
  }
}
function startRoutedBusiness(type: BusinessType, text: string, mode?: ThinkingMode) {
  if (busy.value || entryStart || !canStart(type)) return;
  return run(() => startBusiness(type, text, undefined, undefined, undefined, undefined, mode));
}
function chooseEntryOption(opt: { value: string; label: string }) {
  entryText.value = opt.label;
  void routeEntry();
}
function pushEntry(turn: EntryHistoryTurn) {
  inquiryHistory.value.push(turn);
  entryText.value = '';
  pinned = true;
  void nextTick(settle);
}
function recordInquiry(text: string, answer: ProcurementInquiryResult) {
  const item = answer.topic !== 'directory_price' ? inquiryItem.value
    : answer.status === 'found' ? ('items' in answer ? '' : answer.item.item_id)
    : /换|目录/.test(text) ? '' : inquiryItem.value;
  clearProcurementEntryState({ item });
  pushEntry({ text, inquiry: answer });
}
async function resumeEntryStart(start: NonNullable<typeof entryStart>, valid: () => boolean) {
  try {
    await startBusiness('procurement', start.intake.turns.map(turn => turn.text).join('；'), undefined, start.intake, valid, start.consultation);
  } catch (e) {
    if (!valid()) return;
    entryRecovery.value = { sid: creationAttempt?.sid };
    error.value = e instanceof Error ? e.message : '暂时无法确认会话保存结果。';
  }
}
function retryEntryStart() {
  const start = entryStart;
  const api = props.entryApi;
  if (start) return run(() => resumeEntryStart(start, () => alive && !props.conversationId && entryStart === start && props.entryApi === api));
}
function openCreatedConversation() {
  if (!busy.value && entryRecovery.value?.sid) emit('select', entryRecovery.value.sid);
}
function repeatsRefusedRecipient(text: string) {
  return /不(?:用|必|要)?换|不改|原来|原接收人|原名单|还是.{0,6}(?:他|她|那位|这位|给)/.test(text);
}
async function openProcurementIntake(text: string, valid: () => boolean, unified: boolean, explicitButton: boolean, mode: ThinkingMode) {
  const pending = entryPending.value;
  const repeatRefusal = refusedIntake.value.length > 0 && repeatsRefusedRecipient(text);
  const refusal = repeatRefusal ? refusedIntake.value : [];
  const context = refusal.length ? [...refusal] : [inquiryItem.value, ...pending.map(turn => turn.text)].filter(Boolean);
  const previousKey = pending.at(-1)?.intakeKey;
  const input: ProcurementIntakeInput = {
    content: text,
    context,
    ...(unified ? { unified: true, ...(inquiryItem.value ? { item_id: inquiryItem.value } : {}) } : {}),
    ...(previousKey ? { intake_key: previousKey } : {}),
    ...thinkingModeFields(mode),
  };
  const response = await requestProcurementIntake(write, input);
  if (!valid()) return;
  const demand = response.requirement;
  const hasProduct = !!(demand?.item_id || demand?.lines?.some(line => line.item_id));
  const answer = (fallback: string) => response.ask?.question || response.reply || fallback;
  const reply = (message: string, withInquiry = false) => pushEntry({
    text, answer: { status: 'intake_reply', message },
    inquiry: withInquiry ? response.inquiry ?? undefined : undefined,
  });
  if (response.ask?.type === 'restart') {
    clearProcurementEntryState();
    reply(answer('采购澄清已过期，请重新说明完整采购需求。'));
    return;
  }
  if (response.intent === 'withdrawn') {
    clearProcurementEntryState();
    reply(answer('已暂停采购办理，未创建或提交申请。'));
    return;
  }
  if (response.status === 'forbidden' || response.action === 'forbidden' ||
      (!canStart('procurement') && (response.status === 'ready' || !unified))) {
    // Refusal only rolls its text context when the user insists; never retain keys or catalog selection.
    clearProcurementEntryState({ refusal: [...refusal, ...pending.map(turn => turn.text), text].slice(-MAX_ENTRY_ROUNDS) });
    reply(answer('当前身份无权办理采购。'), true);
    return;
  }
  if (response.status === 'condition_not_met' || response.action === 'condition_not_met') {
    clearProcurementEntryState();
    reply(answer('可复用席位不足，未开始办理。'), true);
    return;
  }
  if (response.status === 'unavailable' || response.action === 'unavailable') {
    clearProcurementEntryState();
    reply(answer('暂时无法核实库存或目录，未开始办理。'));
    return;
  }
  if (response.action === 'inquiry' && response.inquiry) {
    recordInquiry(text, response.inquiry);
    return;
  }
  if (response.action === 'route_business' && response.routing) {
    clearProcurementEntryState();
    pushEntry({ text, mode, answer: {
      status: 'other_business', routing: response.routing,
      message: response.reply || response.routing.message || '',
    } });
    return;
  }
  if (response.action === 'reply' || response.status === 'not_handled' ||
      (response.intent === 'none' && !response.ask)) {
    reply(answer('请明确要办理的采购需求，说明要采购的商品和数量。'), true);
    return;
  }
  const intakeKey = response.intake_key ?? undefined;
  const turns = [...pending, { text, intakeKey, mode }];
  if (response.status === 'ready' && hasProduct) {
    const { intake_key: _previousKey, ...createInput } = input;
    entryStart = {
      text, explicitButton,
      consultation: response.inquiry ? { inquiry: response.inquiry, message: response.reply || undefined } : undefined,
      intake: {
        input: { ...createInput, ...(intakeKey ? { intake_key: intakeKey } : {}) },
        turns,
        itemId: (demand?.lines?.length ?? 0) > 1 ? undefined : demand?.item_id,
      },
    };
    await resumeEntryStart(entryStart, valid);
    return;
  }
  if (turns.length >= MAX_ENTRY_ROUNDS) {
    clearProcurementEntryState();
    reply('已达到 8 轮澄清上限，请在下一条消息中重新说明完整采购需求。', true);
    return;
  }
  refusedIntake.value = [];
  entryPending.value = turns;
  entryAskType = response.ask?.type;
  pushEntry({ text, inquiry: response.inquiry ?? undefined, answer: {
    status: 'intake_reply',
    message: answer(response.status === 'ready' ? '请明确要采购的商品和数量。' : '请说明要采购哪款商品、需要几席？'),
    options: response.ask?.options,
  } });
}
async function routeEntry(explicitButton = false) {
  if (entryStart) return retryEntryStart();
  const original = entryText.value;
  const text = explicitButton ? '开始办理采购' : original;
  const modeSnapshot = thinkingMode.value;
  const retryRouting = !explicitButton && routingAttempt?.text === text && !routingAttempt.complete;
  if (!text.trim() || (explicitButton && !inquiryItem.value)) return;
  if (/^(好[的啊]?|可以|对[的]?|是[的]?|嗯|确认)[。！!\s]*$/.test(text.trim())) {
    entryNotice.value = "请明确要办理的采购需求。单独确认不会开始办理或提交申请。";
    return;
  }
  await run(async () => {
    const freshDraft = /^(?:请\s*)?(?:(?:帮|给)我\s*)?(?:准备|起草|新建|创建)\s*(?:一份|一个)?\s*(?:软件)?采购草稿/.test(text.trim());
    const replacesUnmatchedItem =
      entryAskType === 'item' &&
      !explicitButton &&
      !/^(?:改为|换成|替换|就选|选|我是想买)/.test(text.trim()) &&
      /(?:先买后分配|(?:采购|购买|订购|申请(?:采购)?)\s*(?:[0-9]+|[一两二三四五六七八九十])\s*[位名个席套份])/.test(text.trim());
    const continuingRules = entryMode === 'rules' && entryPending.value.length > 0 && !replacesUnmatchedItem;
    const unified = modelAvailable.value === true && !explicitButton && !continuingRules;
    const mode = unified ? 'unified' : 'rules';
    if (explicitButton || freshDraft || replacesUnmatchedItem || (entryMode && entryMode !== mode)) {
      const item = explicitButton || (unified && freshDraft) ? inquiryItem.value : '';
      clearProcurementEntryState({ item });
    }
    entryMode = mode;
    clearPolicySearch();
    const generation = policyGeneration;
    const procurementGeneration = entryGeneration;
    entryNotice.value = '';
    routingResult.value = null;
    routingClarification.value = null;
    const valid = () => alive && generation === policyGeneration && procurementGeneration === entryGeneration && entryText.value === original && !props.conversationId;
    try {
      if (unified && !retryRouting) {
        await openProcurementIntake(text, valid, true, false, modeSnapshot);
        return;
      }
      if (!retryRouting && !explicitButton && requestsFormalQuote(text)) {
        const item = inquiryItem.value;
        clearProcurementEntryState({ item });
        entryNotice.value = (item
          ? `当前目录已选 ${item}。请确认要采购的商品并明确数量。`
          : '请先选择商品并明确数量，可先查询采购目录。')
          + ' 发送采购需求（如「申请采购 [商品] [数量] 席」）来准备草稿。草稿就绪后，再单独请求当前草稿的正式报价。本轮未取报价或提交申请。';
        return;
      }
      const topic = !retryRouting && !freshDraft && !explicitButton ? inquiryTopic(text) : null;
      if (topic) {
        const answer = await requestProcurementInquiry(write, {topic, text, ...(inquiryItem.value ? { item_id: inquiryItem.value } : {})});
        if (valid()) recordInquiry(text, answer);
        return;
      }
      const repeatRefusal = refusedIntake.value.length > 0 && repeatsRefusedRecipient(text);
      const needsIntake = (repeatRefusal || entryPending.value.length || inquiryItem.value || /采购|席|先买|给我办|办[两三几]|补买|[\w-]+-seat/i.test(text)) && !/差旅|报销|入职|离职|转岗|退款|取消/.test(text);
      if (!retryRouting && (freshDraft || explicitButton || needsIntake)) {
        await openProcurementIntake(text, valid, false, explicitButton, modeSnapshot);
        return;
      }
      if (!retryRouting && modelAvailable.value === false) { entryNotice.value = '请明确要办理的采购需求，或选择下方业务。'; return; }
      if (routingAttempt?.text !== text || (routingAttempt.complete && routingAttempt.mode !== modeSnapshot)) {
        routingAttempt = { text, key: crypto.randomUUID(), mode: modeSnapshot, complete: false };
      }
      const attempt = routingAttempt;
      const result = await write("/v1/assistant/routing", { text, ...thinkingModeFields(attempt.mode) }, attempt.key);
      attempt.complete = result.reason !== 'assistant_routing_in_progress_or_interrupted';
      if (!valid()) return;
      routingResult.value = result;
      if (result.kind === "policy") await searchPolicy(text.trim(), generation);
      else if (result.kind === "business" && !result.second && result.can_start) {
        if (result.business === 'procurement') await openProcurementIntake(text, valid, false, false, attempt.mode);
        else await startBusiness(result.business, text, undefined, undefined, valid, undefined, attempt.mode);
      }
    } catch (e) {
      if (!valid()) return;
      if (!entryStart && e instanceof ApiError && [400, 409, 422].includes(e.status)) clearProcurementEntryState();
      throw e;
    }
  });
}
async function searchPolicy(query: string, generation: number) {
  if ([...query].length > 200) {
    policySearch.value = { message: "制度问题最多 200 字，请缩短后重试。" };
    return;
  }
  policySearch.value = { message: "正在检索制度原文…" };
  let result: PolicySearch;
  try {
    const { items }: { items: PolicyExcerpt[] } = await write("/v1/policies/search", { query });
    result = items.length ? { items } : { message: "没有检索到相关的制度原文。" };
  } catch (e) {
    result = { message: e instanceof ApiError && e.status === 403
      ? "当前身份不能查看制度原文。"
      : "制度检索失败，请稍后重试。" };
  }
  if (alive && generation === policyGeneration) policySearch.value = result;
}
function chooseRouting(type: BusinessType) {
  const attempt = routingAttempt;
  if (busy.value || !attempt || entryText.value !== attempt.text || !canStart(type)) return;
  if (type === 'procurement' || !routingChoices.value.includes(type) || routingResult.value?.can_scope_choice !== true) {
    routingClarification.value = type;
    return;
  }
  return run(() => startBusiness(type, attempt.text, attempt.key, undefined, undefined, undefined, attempt.mode));
}
// 保存一轮需求。响应丢失后重试沿用同一 turn_key，由服务端去重。
async function saveTurn(text = content.value) {
  const targetId = current.value.id;
  const convGen = conversationGeneration;
  const signature = JSON.stringify([targetId, text]);
  if (turnAttempt?.signature !== signature) {
    const mode = thinkingMode.value;
    turnAttempt = {
      signature,
      mode,
      body: {
        turn_key: crypto.randomUUID(),
        expected_version: current.value.version,
        content: text,
        ...thinkingModeFields(mode),
      },
    };
  }
  const { body, mode } = turnAttempt;
  let saved;
  try {
    saved = await scopedWrite(root + "/" + targetId + "/turns", body, 'conversation');
  } catch (failure) {
    if (alive && convGen === conversationGeneration && failure instanceof ScopedWriteError) {
      const kind = classifyAssistantError(failure.error, failure.context).kind;
      // Once a receipt is uncertain, even a later version conflict does not prove non-commit.
      turnUncertain.value = kind === 'uncertain' || turnUncertain.value;
      if (!turnUncertain.value) turnAttempt = null;
    }
    throw failure;
  }
  if (!alive || convGen !== conversationGeneration) return null;
  if (typeof saved?.version === "number") {
    const revision = current.value.business_type === 'procurement' && saved.current_revision === undefined
      ? current.value.current_revision : saved.current_revision;
    syncConversationVersion(targetId, saved.version, revision, convGen);
  }
  if (content.value === text) content.value = "";
  turnUncertain.value = false;
  turnAttempt = null;
  return { turn_key: body.turn_key as string, version: saved.version as number, reply: procurementReply(saved), mode };
}
async function investigateTurn(turn: { turn_key: string; version: number }, mode: ThinkingMode, savedTurn = false) {
  const sid: string = current.value.id;
  if (!runAttempt || runAttempt.sid !== sid || runAttempt.turnKey !== turn.turn_key || runAttempt.version !== turn.version) {
    runAttempt = { sid, turnKey: turn.turn_key, version: turn.version, mode };
  }
  const attempt = runAttempt;
  try {
    return await scopedWrite(root + "/" + sid + "/runs", {
      turn_key: attempt.turnKey,
      expected_version: attempt.version,
      ...thinkingModeFields(attempt.mode),
    }, 'conversation', undefined, savedTurn);
  } catch (e) {
    if (runAttempt === attempt && e instanceof ScopedWriteError && classifyAssistantError(e.error, e.context).kind !== 'uncertain') {
      runAttempt = null;
    }
    throw e;
  }
}
async function turn() {
  if (turnBlockedReason.value) return;
  await run(async () => {
    if (await saveTurn()) await reloadAfterSavedTurn();
  });
}
async function reloadAfterSavedTurn() {
  // Until the read succeeds, the write receipt alone cannot prove the old proposal is current.
  if (current.value?.business_type === 'procurement') requiresReload.value = true;
  try {
    await load();
  } catch (cause) {
    throw new SavedTurnReadError(cause);
  }
}
async function investigate() {
  if (investigateReason.value) return;
  await run(async () => {
    const last = lastTurn.value;
    if (!last) return;
    await investigateTurn(last, thinkingMode.value);
    await load();
  });
}
// 发送并查证：先保存，再对刚保存的这一轮发起查证。两步都由这一次点击触发，
// 保存成功而查证失败时，重新读取后这一轮仍在，可单独再查证。
async function send(text = content.value) {
  if (turnReason(text)) return;
  await run(async () => {
    const saved = await saveTurn(text);
    if (!saved) return;
    if (current.value?.business_type === 'procurement') {
      const generation = conversationGeneration;
      await reloadAfterSavedTurn();
      const latest = current.value?.turns.at(-1);
      if (!alive || conversationGeneration !== generation || latest?.turn_key !== saved.turn_key || !current.value) return;
      if (latest?.separate_demand) {
        const {item_id: itemId, quantity} = latest.separate_demand;
        const text = `申请采购 ${itemId} ${quantity} 席`;
        const mode = saved.mode;
        await startBusiness('procurement', text, undefined, {
          input: { content: text, context: [], ...thinkingModeFields(mode) }, turns: [{ text, mode }], itemId,
        });
        return;
      }
      if (latest?.seat_aftercare || latest?.revision_draft || latest?.revision_blocked || latest?.separate_blocked) return;
      if (saved.reply || procurementReply(latest) || !canInvestigate.value) return;
    }
    await investigateTurn(saved, saved.mode, true);
    await load();
  });
}
function selectPerson(choice: any) {
  if (runOriginal.value)
    content.value = `${runOriginal.value}，目标人员 ${choice.display_name || choice.person_id}（${choice.department_id} / ${choice.person_id}）`;
}
async function prepare() {
  if (pendingConfirmation.value || turnUncertain.value || restoreAttempt.value) return;
  await run(async () => {
    const generation = conversationGeneration;
    const request: any = {
      business_type: current.value.business_type,
      target_person_id: target.value,
      text: "通过持久会话提出人员办理需求",
      proposed_effective_at: new Date(effective.value).toISOString(),
      auto_execute: true,
    };
    if (request.business_type === "role_change") {
      request.target_department_id = department.value;
      request.target_job_role = jobRole.value;
    }
    const correctionId = selectedUnfinished.value?.correctionId;
    const signature = JSON.stringify([current.value.id, request, correctionId || ""]);
    if (proposalUncertain.value && proposalAttempt?.signature !== signature) {
      error.value = '办理单结果待核对，请用原填写内容重试，勿另起方案。';
      return;
    }
    if (proposalAttempt?.signature !== signature)
      proposalAttempt = {
        signature,
        body: {
          proposal_key: crypto.randomUUID(),
          expected_version: current.value.version,
          request,
          ...(correctionId ? { correction_id: correctionId } : {}),
        },
      };
    try {
      await scopedWrite(root + '/' + current.value.id + '/proposals', proposalAttempt.body, 'proposal');
    } catch (e) {
      if (alive && generation === conversationGeneration && e instanceof ScopedWriteError) {
        proposalUncertain.value ||= classifyAssistantError(e.error, e.context).kind === 'uncertain';
        if (!proposalUncertain.value) proposalAttempt = null;
      }
      throw e;
    }
    if (!alive || generation !== conversationGeneration) return;
    proposalUncertain.value = false;
    proposalAttempt = null;
    selectedUnfinished.value = null;
    await load();
  });
}
// 确认并提交。已有确认记录时（上次确认成功但提交没完成，或提交后按原确认重放）只发提交。
async function confirmAndSubmit() {
  const isProcurement = current.value?.business_type === 'procurement';
  if (pendingConfirmation.value && !isProcurement && pendingConfirmation.value.cid &&
      proposal.value?.proposal_digest === pendingConfirmation.value.digest && proposal.value?.available) {
    // The original non-procurement control replays the same confirmed operation.
    await submitConfirmation(true);
    return;
  }
  if (pendingConfirmation.value || turnUncertain.value || proposalUncertain.value || proposalRejection.value ||
      (isProcurement && (!procurementConfirmation.value || confirmReason.value))) return;
  await submitConfirmation();
}
async function submitConfirmation(recover = false) {
  await run(async () => {
    const p = proposal.value;
    const sid = current.value.id;
    const isProcurement = current.value.business_type === 'procurement';
    const generation = conversationGeneration;
    const base = root + '/' + sid;
    const pending = pendingConfirmation.value;
    if (recover ? pending?.sid !== sid : !p) return;
    if (isProcurement && !recover && (!p || current.value.current_revision !== p.revision)) return;
    const attempt: ConfirmationAttempt = pending ?? {
      sid, digest: p.proposal_digest, cid: p.confirmation_id,
      body: { confirmation_key: crypto.randomUUID(), expected_version: current.value.version,
        revision: p.revision, proposal_digest: p.proposal_digest },
    };
    const stillHere = () => alive && generation === conversationGeneration && current.value?.id === sid;
    let context: AssistantErrorContext = { scope: 'proposal', expectedVersion: attempt.body.expected_version };
    try {
      if (!attempt.cid) {
        const receipt = await write(base + '/confirmations', attempt.body);
        if (!stillHere()) return;
        if (typeof receipt?.confirmation_id !== 'string' || !receipt.confirmation_id) throw new Error();
        attempt.cid = receipt.confirmation_id;
      }
      const cid = attempt.cid;
      if (!cid) throw new Error();
      context = { scope: 'submission' }; // /submissions does not accept expected_version.
      if (recover && pending?.cid && isProcurement) {
        try {
          const receipt = await props.api(base + '/submissions/' + encodeURIComponent(cid));
          if (!approvalRef(receipt?.request_ref)) throw new Error();
          if (stillHere()) {
            pendingConfirmation.value = undefined;
            requiresReload.value = true;
            await load();
          }
          return;
        } catch (error) {
          if (!stillHere()) return;
          if (!(error instanceof ApiError && error.status === 404 && error.code === 'assistant_submission_not_committed')) throw error;
        }
        // An intervening edit can invalidate the old confirmation; look it up,
        // but never send it to submit when its original proposal is no longer current.
        if (!p?.available || p.proposal_digest !== attempt.digest || current.value.current_revision !== attempt.body.revision) {
          pendingConfirmation.value = undefined;
          error.value = '未查到原回执，旧方案已失效。请按当前需求重新预演。';
          return;
        }
      }
      if (p?.proposal_digest === attempt.digest) p.confirmation_id = attempt.cid;
      await write(base + '/submissions', { confirmation_id: attempt.cid }, attempt.cid);
    } catch (error) {
      if (stillHere()) {
        const kind = classifyAssistantError(error, context).kind;
        pendingConfirmation.value = kind === 'uncertain' || (kind === 'version-conflict' && recover) ? attempt : undefined;
      }
      throw new ScopedWriteError(error, context);
    }
    if (stillHere()) {
      pendingConfirmation.value = undefined;
      if (current.value.business_type === 'procurement') requiresReload.value = true;
      await load();
    }
  });
}
async function forget() {
  forgetArmed.value = false;
  await run(async () => {
    await props.api(root + "/" + current.value.id, { method: "DELETE" });
    if (alive) emit("select", "");
  });
}
async function history(revision: number) {
  await run(async () => {
    const targetId = current.value.id;
    const version = current.value.version;
    const generation = loadGeneration;
    const convGen = conversationGeneration;
    const p = await props.api(
      root + "/" + targetId + "/proposals/" + revision,
    );
    if (alive && convGen === conversationGeneration && generation === loadGeneration &&
        props.conversationId === targetId && current.value?.id === targetId && current.value.version === version) {
      proposal.value = current.value.business_type === 'procurement' && current.value.current_revision !== revision
        ? { ...p, available: false } : p;
      openPane('proposal');
    }
  });
}
function resetEntryView() {
  clearProcurementEntryState();
  inquiryHistory.value = [];
  entryText.value = '';
  routingAttempt = null;
  routingResult.value = null;
  routingClarification.value = null;
  clearPolicySearch();
}
function newConversation() {
  if (entryStart) return;
  takeConsultation();
  resetEntryView();
  error.value = '';
  requiresReload.value = false;
  emit('select', '');
}
watch([token, () => props.api], () => {
  readyConsultation.value = undefined;
  restoreAttempt.value = undefined;
  conflictVersionFloor = undefined;
  staleProposalDigest.value = undefined;
  pendingConfirmation.value = undefined;
  turnUncertain.value = false;
  proposalUncertain.value = false;
  turnAttempt = null;
  runAttempt = null;
  proposalAttempt = null;
  discardAttempt.value = undefined;
  successorNotice.value = '';
  successorRequest.value = undefined;
  successorWorkspacePending.value = false;
  successorSubmissionUnknown.value = false;
  restoreVersionFloor = undefined;
  selectedRestoreKey.value = '';
  restoredNotice.value = false;
  resetEntryView();
}, { flush: 'sync' });
watch(
  () => props.conversationId,
  (nextId, prevId) => {
    if (nextId === prevId) return;
    takeConsultation(nextId);
    if (current.value?.business_type === 'procurement') content.value = '';
    rejectedPreview.value = undefined;
    rejectedRevision.value = null;
    restoreAttempt.value = undefined;
    conflictVersionFloor = undefined;
    staleProposalDigest.value = undefined;
    pendingConfirmation.value = undefined;
    turnUncertain.value = false;
    proposalUncertain.value = false;
    turnAttempt = null;
    runAttempt = null;
    proposalAttempt = null;
    discardAttempt.value = undefined;
    successorNotice.value = '';
    successorRequest.value = undefined;
    successorWorkspacePending.value = false;
    successorSubmissionUnknown.value = false;
    restoreVersionFloor = undefined;
    selectedRestoreKey.value = '';
    restoredNotice.value = false;
    conversationGeneration++;
    resetEntryView();
    savedWorkspace.value = null;
    requiresReload.value = false;
    loadGeneration++;
    turnAttempt = null;
    proposalAttempt = null;
    error.value = "";
    current.value = null;
    assistantRun.value = null;
    proposal.value = null;
    procurementResults.value = [];
    events.value = [];
    unfinishedItems.value = [];
    selectedUnfinished.value = null;
    resetPane();
    void runLoad(true);
  },
);
onMounted(() => {
  takeConsultation(props.conversationId);
  void runLoad();
  const content = scroller.value?.firstElementChild;
  if (content && typeof ResizeObserver !== "undefined") {
    watcher = new ResizeObserver(settle);
    watcher.observe(content);
  }
});
onBeforeUnmount(() => {
  alive = false;
  watcher?.disconnect();
  current.value = null;
  assistantRun.value = null;
  procurementResults.value = [];
  proposal.value = null;
  events.value = [];
  unfinishedItems.value = [];
  selectedUnfinished.value = null;
  resetPane();
  items.value = [];
  content.value = "";
  resetEntryView();
});
</script>
<template>
  <div class="assistant-shell" :class="{ 'has-pane': paneVisible }">
    <Teleport :to="sideTarget || undefined" :disabled="!sideTarget">
      <section class="assistant-side" aria-label="会话区">
        <button
          type="button"
          class="side-new"
          :disabled="busy"
          @click="newConversation"
        >
          新办理
        </button>
        <h2>最近办理</h2>
        <p v-if="!items.length" class="side-empty">当前范围暂无会话</p>
        <ul v-else>
          <li v-for="item in items" :key="item.id">
            <button
              type="button"
              class="sess"
              :aria-current="item.id === conversationId ? 'true' : undefined"
              :disabled="busy"
              @click="emit('select', item.id)"
            >
              <span class="t">{{ sessionTitle(item) }}</span>
              <span class="m">
                <span>{{ sessionMeta(item) }}</span>
                <span class="num">{{ item.id.slice(0, 8) }}</span>
              </span>
            </button>
          </li>
        </ul>
      </section>
    </Teleport>

    <section class="assistant-conv" aria-label="对话区">
      <div class="conv-head">
        <div class="col">
          <div class="conv-title">
            <h1>{{ title }}</h1>
            <p v-if="current" class="conv-meta">
              {{ labels[current.business_type as BusinessType] }}，会话版本
              {{ current.version }}，保存至 {{ clock(current.expires_at) }}
              <a href="#/assistant" @click.prevent="newConversation">换一个业务</a>
            </p>
          </div>
          <button
            type="button"
            class="quiet-btn"
            :disabled="busy"
            @click="runLoad()"
          >
            重新读取
          </button>
          <button
            v-if="current && !forgetArmed"
            type="button"
            class="quiet-btn"
            :disabled="busy"
            @click="forgetArmed = true"
          >
            删除对话
          </button>
        </div>
      </div>
      <div v-if="current && forgetArmed" class="conv-confirm" role="group" aria-label="确认删除对话">
        <div class="col">
          <p>删除后对话内容不可恢复。已提交的申请和审计记录不受影响。</p>
          <button type="button" class="danger-btn" :disabled="busy" @click="forget">
            确认删除
          </button>
          <button type="button" class="quiet-btn" @click="forgetArmed = false">
            取消
          </button>
        </div>
      </div>
      <div v-if="error || proposalRejection" class="conv-alert">
        <p class="col" role="alert">{{ error || proposalRejection?.message }}</p>
      </div>
      <div v-if="modelAvailable === false" class="conv-notice" role="status">
        <div class="col">
          <p>未配置模型，可以使用工作台办理。</p>
          <button
            v-if="current && !savedWorkspace?.draft"
            type="button"
            :disabled="busy"
            @click="emit('open', current.business_type)"
          >
            去工作台办理
          </button>
          <a v-else href="#/workspace/home">去工作台</a>
        </div>
      </div>
      <div v-if="proposal" class="sheet-jump">
        <div class="col">
          <button type="button" class="quiet-btn" @click="showSheet">
            {{ sheetState?.text }}，看办理单
          </button>
        </div>
      </div>

      <div v-if="!proposal && current?.proposals.length" class="sheet-jump">
        <div class="col">
          <button v-for="p in current.proposals" :key="p.revision" type="button" class="quiet-btn" :disabled="busy" @click="history(p.revision)">
            查看版本 {{ p.revision }}
          </button>
        </div>
      </div>

      <section v-if="activeSuccessor || discardAttempt || successorReadOnly || successorNotice || successorRequest || successorWorkspacePending" class="col" aria-label="会话修订管理">
        <button v-if="activeSuccessor || discardAttempt" type="button" class="quiet-btn" :disabled="writeBlocked" @click="discardSuccessor">{{ !activeSuccessor ? '核对放弃结果' : '放弃本会话修订草稿' }}</button>
        <p v-if="successorNotice" role="status">{{ successorNotice }}</p>
        <a v-if="successorRequest" :href="requestHref(successorRequest)">查看已办理的申请</a>
        <button v-if="successorWorkspacePending" type="button" class="quiet-btn" :disabled="busy" @click="emit('procurement-workspace', current.id)">去采购工作台核对原提交</button>
        <template v-if="successorReadOnly">
          <p>本会话没有活动修订草稿。</p>
          <a v-if="restartSource" :href="requestHref({kind: 'approval', id: restartSource})">查看原申请</a>
          <form v-if="restartSource" @submit.prevent="restartSuccessor">
            <label>修订目标席数 <input v-model.number="restartQuantity" type="number" min="1" max="10" required :disabled="writeBlocked" /></label>
            <button type="submit" class="quiet-btn" :disabled="writeBlocked || restartQuantity === ''">重新起草修订</button>
          </form>
        </template>
      </section>
      <section v-if="restoreOptions.length" class="col" aria-label="采购草稿历史">
        <p v-if="restoredNotice" role="status">已重新读取当前采购草稿。</p>
        <template v-if="undoTarget">
          <button type="button" class="quiet-btn" :disabled="!!restoreNativeBlock(undoTarget)" :aria-disabled="restoreTargetBlocked(undoTarget) || undefined" :aria-describedby="restoreBlock(undoTarget) ? 'assistant-undo-block' : undefined" @click="restoreDraft(undoTarget)">撤销上次有效编辑</button>
          <span v-if="restoreBlock(undoTarget)" id="assistant-undo-block" class="saved-note">{{ restoreBlock(undoTarget) }}</span>
        </template>
        <label v-if="historicalTargets.length">
          历史草稿版本
          <select v-model="selectedRestoreKey" :disabled="writeBlocked">
            <option value="" disabled>选择版本</option>
            <option v-for="row in historicalTargets" :key="row.version" :value="'turn_key' in row.target ? row.target.turn_key : ''">版本 {{ row.version }}</option>
          </select>
        </label>
        <template v-if="historicalTargets.length">
          <button type="button" class="quiet-btn" :disabled="!!restoreNativeBlock(selectedRestoreTarget)" :aria-disabled="restoreTargetBlocked(selectedRestoreTarget) || undefined" :aria-describedby="restoreBlock(selectedRestoreTarget) ? 'assistant-restore-block' : undefined" @click="restoreDraft(selectedRestoreTarget)">还原到指定历史版本</button>
          <span v-if="restoreBlock(selectedRestoreTarget)" id="assistant-restore-block" class="saved-note">{{ restoreBlock(selectedRestoreTarget) }}</span>
        </template>
        <template v-if="initialTarget">
          <button type="button" class="quiet-btn" :disabled="!!restoreNativeBlock(initialTarget)" :aria-disabled="restoreTargetBlocked(initialTarget) || undefined" :aria-describedby="restoreBlock(initialTarget) ? 'assistant-reset-block' : undefined" @click="restoreDraft(initialTarget)">重置为空草稿</button>
          <span v-if="restoreBlock(initialTarget)" id="assistant-reset-block" class="saved-note">{{ restoreBlock(initialTarget) }}</span>
        </template>
      </section>
      <div
        ref="scroller"
        class="conv-turns"
        :class="{ 'is-start': !current }"
        @wheel.passive="release"
        @touchmove.passive="release"
        @mousedown="release"
        @keydown="release"
      >
        <div class="col">
          <template v-if="current">
            <p v-if="lastTurn?.revision_blocked" role="status">{{ lastTurn.revision_blocked }}</p>
            <p v-if="lastTurn?.separate_blocked" role="status">{{ lastTurn.separate_blocked }}</p>
            <section v-if="revisionDraft" aria-label="采购修订草稿">
              <p>修订原申请 {{ revisionDraft.parent_id }} · 目标总数 {{ revisionDraft.target_quantity }} 席</p>
              <p>修订尚未提交，原申请未改动。</p>
            </section>
            <section v-if="savedWorkspace?.draft" aria-label="已保存采购草稿">
              <p>已保存草稿 · 版本 {{ savedWorkspace.version }} · {{ savedWorkspace.draft.purpose }}</p>
              <p v-if="savedWorkspace.changed_fields?.length">工作台已更新：{{ savedWorkspace.changed_fields.map(f => f === 'lines' ? '商品、数量或接收人' : '采购用途').join('、') }}。</p>
              <p v-for="line in savedWorkspace.draft.lines" :key="line.item_id">{{ line.item_id }} {{ line.quantity }} 席；已知接收人 {{ line.assignee_ids.length }} 人，待指定 {{ line.quantity - line.assignee_ids.length }} 人。</p>
              <p v-if="savedWorkspace.draft.budget_cents !== null">本次预算上限 {{ money(savedWorkspace.draft.budget_cents) }}</p>
              <a v-if="savedWorkspace.request_ref" :href="requestHref(savedWorkspace.request_ref)">已关联申请 {{ savedWorkspace.request_ref.id }}</a>
              <button v-else-if="savedWorkspace.draft.assignment_intent === 'buy_then_assign'" type="button" :disabled="writeBlocked" @click="emit('procurement-workspace', current.id)">去采购工作台</button>
            </section>
            <article
              v-if="unfinishedItems.length"
              class="turn"
              aria-label="未办完申请"
            >
              <div class="who"><b>助手</b></div>
              <div class="say">
                <p
                  v-for="item in unfinishedItems"
                  :key="item.request_ref.kind + ':' + item.request_ref.id"
                >
                  <template v-if="item.case === 'running'">
                    {{ item.target }}的{{
                      shortBusinessLabels[item.business_type as BusinessType] ||
                      item.business_type
                    }}申请正在办理，{{ item.label }}。不用重新申请。
                    <a :href="item.href">查看进度</a>
                  </template>
                  <template v-else-if="item.case === 'unknown'">
                    有一步的结果还没确认，系统会按原记录核对。核对清楚前不能重办。
                    <a :href="item.href">去原申请核对</a>
                  </template>
                  <template v-else-if="item.case === 'resumable'">
                    {{ item.target }}的{{
                      shortBusinessLabels[item.business_type as BusinessType] ||
                      item.business_type
                    }}申请停下了。已办好：{{
                      item.done?.length ? item.done.join("、") : "无"
                    }}；还剩：{{
                      item.remaining?.length ? item.remaining.join("、") : "无"
                    }}。<template v-if="undoHint(item.business_type)">
                      {{ undoHint(item.business_type) }}。</template
                    >
                   <a v-if="hasSuccessorProjection || successorBoundary > 0" :href="requestHref(item.request_ref)">查看原申请</a>
                    <button
                      v-else
                      type="button"
                      class="quiet-btn"
                      :disabled="busy"
                      @click="resumeUnfinished(item)"
                    >
                      接着办剩余部分
                    </button>
                  </template>
                  <template v-else-if="item.case === 'needs_return' || item.case === 'returned_unverified'">
                    {{ item.target }}的{{
                      shortBusinessLabels[item.business_type as BusinessType] ||
                      item.business_type
                    }}申请停下了{{
                      item.done?.length ? "，已办好：" + item.done.join("、") : ""
                    }}。<template v-if="item.case === 'returned_unverified'"
                      >已退回补正，暂时无法核验续办来源。</template
                    ><template v-else
                      >要接着办，需要先由该关口的审批人退回补正。</template
                    ><template v-if="undoHint(item.business_type)"
                    >
                      {{ undoHint(item.business_type) }}。</template
                    >
                    <a :href="item.href">{{
                      item.case === 'returned_unverified' ? "去原申请核对" : "去原申请"
                    }}</a>
                  </template>
                </p>
              </div>
            </article>
            <template v-for="(entry, index) in thread" :key="entry.key">
              <article
                v-if="entry.kind === 'turn'"
                class="turn me"
                :data-latest="latest(index)"
              >
                <div class="who">
                  <b>我</b
                  ><time v-if="entry.turn.created_at" class="num">{{
                    clock(entry.turn.created_at)
                  }}</time>
                </div>
                <div class="say">
                  <p>{{ entry.turn.content }}</p>
                  <p v-if="entry.turn.business_clarification" role="alert" class="turn-warn">业务目标已变化或存在冲突，原方案与确认已失效。请明确目标并新建对应业务会话。</p>
                </div>
              </article>
              <article v-else-if="entry.kind === 'summary'" class="turn" :data-latest="latest(index)">
                <div class="who"><b>助手</b></div>
                <div class="say"><p>{{ entry.summary }}</p></div>
              </article>
              <article v-else-if="entry.kind === 'consultation'" class="turn" :data-latest="latest(index)">
                <div class="who"><b>助手</b></div>
                <section class="say" aria-label="采购咨询结果">
                  <p v-if="entry.message">{{ entry.message }}</p>
                  <InquiryResult :inquiry="entry.inquiry" />
                </section>
              </article>
              <article v-else class="turn" :data-latest="latest(index)">
                <div class="who"><b>助手</b></div>
                <section class="say" aria-label="查证结果">
                  <span class="mode" :class="'mode-' + assistantRun.mode">{{
                    assistantRun.mode === "structured"
                      ? "结构化办理模式"
                      : assistantRun.mode === "test_model"
                        ? "模型替身验证"
                        : "受限模型查证"
                  }}</span>
                  <p class="run-meta">
                    {{
                      sheetAfterRun
                        ? "查证后已生成办理单"
                        : runStates[assistantRun.status] || "等待核对"
                    }}，模型调用
                    {{ assistantRun.usage.model_calls }} 次，查询
                    {{ assistantRun.usage.tool_calls }} 次（{{
                      assistantRun.provider
                    }}
                    / {{ assistantRun.model }}）
                  </p>
                  <p v-if="assistantRun.status === 'running'">
                    查证正在处理，稍后点击重新读取；不会自动重复调用模型。
                  </p>
                  <p v-if="sheetAfterRun">
                    办理单已生成，请在办理单里核对并确认；需求有变化时再发送并查证。
                  </p>
                  <p v-else-if="assistantRun.status === 'stale'">
                    已有新的需求版本，请对最新轮次重新查证。
                  </p>
                  <template v-if="assistantRun.result">
                    <template v-if="assistantRun.result.explanation">
                      <p>{{ assistantRun.result.explanation.headline }}</p>
                      <ul v-if="assistantRun.result.explanation.facts?.length">
                        <li v-for="fact in assistantRun.result.explanation.facts" :key="fact">{{ fact }}</li>
                      </ul>
                      <p v-if="assistantRun.result.explanation.next && assistantRun.result.explanation.next !== explanationAsk?.question">{{ assistantRun.result.explanation.next }}</p>
                      <div v-if="conversationAsk" data-testid="explanation-ask">
                        <p>{{ conversationAsk.question }}</p>
                        <div class="choices">
                          <button v-for="option in conversationAsk.options" :key="option.value" type="button" class="choice-btn" :disabled="busy || (conversationAsk.type === 'business' && !canStart(option.value))" @click="chooseExplanation(option)">
                            {{ conversationAsk.type === 'business' ? `按这句话新开${option.label}办理` : option.label }}
                          </button>
                        </div>
                      </div>
                    </template>
                    <template v-else>
                    <p>{{ assistantRun.result.message }}</p>
                    <p v-if="assistantRun.result.reason" class="run-wait">
                      等待原因：{{
                        reasons[assistantRun.result.reason] ||
                        "本轮查证未完成，请补充资料并保存新轮次后重新查证。"
                      }}
                    </p>
                    <p v-if="assistantRun.result.decision?.candidate">
                      {{ assistantRun.result.decision.candidate.summary }}
                    </p>
                    <ul v-if="assistantRun.result.decision?.candidate?.lines" class="run-lines">
                      <li v-for="line in assistantRun.result.decision.candidate.lines" :key="line.item_id">
                        商品 {{ line.item_id }}，需求 {{ line.quantity ?? "待明确" }} 席<span v-if="line.quote">，报价 {{ line.quote.quantity }} 席
                          {{ money(line.quote.total_cents) }}</span
                        ><span v-if="line.coverage === 'partial'">，仅部分许可可复用，剩余需求待查证</span
                        ><span v-if="line.requires_user_selection">，使用人待明确确认</span>
                      </li>
                    </ul>
                    <ul v-if="assistantRun.result.decision?.questions?.length" class="run-questions">
                      <li
                        v-for="question in assistantRun.result.decision.questions"
                        :key="question"
                      >
                        {{ question }}
                      </li>
                    </ul>
                    </template>
                    <div v-if="current.business_type !== 'procurement' && !assistantRun.result.explanation && assistantRun.result.decision?.choices?.length" class="choices">
                      <button
                        v-for="choice in assistantRun.result.decision.choices"
                        :key="choice.person_id"
                        type="button"
                        class="choice-btn"
                        :disabled="busy"
                        @click="selectPerson(choice)"
                      >
                        选择 {{ choice.display_name || choice.person_id }}（{{
                          choice.department_id
                        }}
                        / {{ choice.person_id }}）
                      </button>
                    </div>
                    <details v-if="assistantRun.result.observations?.length || assistantRun.result.reason" class="basis">
                      <summary>
                        依据：{{
                          (assistantRun.result.observations ?? [])
                            .map((o: any) => toolLabels[o.tool] || o.tool)
                            .join("、")
                        }}
                      </summary>
                      <p v-if="assistantRun.result.reason">原因代码：{{ assistantRun.result.reason }}</p>
                      <div
                        v-for="observation in assistantRun.result.observations"
                        :key="observation.ref"
                        class="basis-item"
                      >
                        <p class="basis-head">
                          证据 {{ observation.ref }}，{{
                            toolLabels[observation.tool]
                          }}，{{
                            observation.complete ? "范围内结果" : "信息不完整"
                          }}。查询时间 {{ time(observation.observed_at) }}，有效至
                          {{ time(observation.expires_at) }}
                        </p>
                        <p v-if="observation.effect === 'auxiliary_quote_write'">
                          本次生成报价辅助记录；未下单、未扣款。
                        </p>
                        <div v-for="item in observation.items" :key="item.ref">
                          <p class="basis-ref">来源 {{ item.ref }}</p>
                          <dl class="basis-rows">
                            <template
                              v-for="[key, value] in evidenceRows(item.data)"
                              :key="key"
                              ><dt>{{ evidenceFields[key] }}</dt>
                              <dd>{{ valueLabel(key, value) }}</dd></template
                            >
                          </dl>
                        </div>
                      </div>
                    </details>
                  </template>
                </section>
              </article>
            </template>

            <article v-if="pendingConfirmation" class="turn" aria-label="原确认恢复">
              <div class="say">
                <p role="status">提交结果待核对。请按原确认核对回执，不要换键重提。</p>
                <button type="button" class="quiet-btn" :disabled="!!writeReason" @click="submitConfirmation(true)">核对原确认结果</button>
                <span v-if="writeReason" class="saved-note">{{ writeReason }}</span>
              </div>
            </article>
            <article v-if="procurementConfirmation" class="turn" aria-label="采购方案确认">
              <div class="who"><b>助手</b></div>
              <div class="say">
                <p>采购方案版本 {{ procurementConfirmation.revision }} 待{{ procurementConfirmation.confirmation_id ? '提交' : '确认' }}。</p>
                <button type="button" class="primary-btn" :disabled="!!confirmReason" :aria-describedby="confirmReason ? 'assistant-confirm-block' : undefined" @click="confirmAndSubmit">
                  {{ procurementConfirmation.confirmation_id ? `提交或恢复版本 ${procurementConfirmation.revision}` : `确认并提交版本 ${procurementConfirmation.revision}` }}
                </button>
                <p v-if="confirmReason" id="assistant-confirm-block" class="saved-note">{{ confirmReason }}</p>
              </div>
            </article>
            <article
              class="turn step"
              :data-latest="thread.length ? undefined : ''"
            >
              <div class="who"><b>办理</b></div>
              <div class="say">
                <template
                  v-if="
                    ['offboarding', 'role_change'].includes(current.business_type)
                  "
                  ><PersonnelAssistant
                    v-if="!busy"
                    :api="api"
                    :conversation="current"
                    :model-run="assistantRun"
                    :model-available="modelAvailable"
                    :correction-id="selectedUnfinished?.correctionId"
                    :retained-count="selectedUnfinished?.retainedCount"
                    @changed="handleChildChanged"
                  />
                  <Teleport v-if="draftTarget" :to="draftTarget">
                  <section class="draft-fields" aria-label="人员方案编辑">
                    <p class="suggest-note">
                      服务端核验当前人员范围。本次仅发起流程，HR 及后续职责仍需确认。
                    </p>
                    <label
                      >目标人员编号<input v-model="target" :disabled="busy" /></label
                    ><label
                      >拟生效时间<input
                        v-model="effective"
                        type="datetime-local"
                        :disabled="busy"
                    /></label>
                    <template v-if="current.business_type === 'role_change'"
                      ><label>目标部门编号<input v-model="department" /></label
                      ><label>目标岗位<input v-model="jobRole" /></label
                    ></template>
                    <p v-if="selectedUnfinished?.correctionId" class="suggest-note">
                      保留已办成的 {{ selectedUnfinished.retainedCount }} 项，本次只办剩余部分
                    </p>
                    <button
                      v-if="selectedUnfinished"
                      type="button"
                      class="quiet-btn"
                      :disabled="busy"
                      @click="selectedUnfinished = null"
                    >
                      改回新办理
                    </button>
                    <button type="button" class="step-cta" :disabled="busy || !target || !effective" @click="prepare">
                      生成新方案版本
                    </button>
                  </section>
                  </Teleport>
                </template>
                <p v-else-if="purchaseWithdrawn && !seatAftercareIntent" role="status">采购办理已暂停。</p>
                <ProcurementAssistant
                  v-else-if="current.business_type === 'procurement' && (!successorReadOnly || seatAftercareIntent)"
                  :key="`${current.id}:${activeSinceVersion}:${successorBoundary}:${seatAftercareIntent ? lastTurn.turn_key : ''}`"
                  :api="api"
                  :conversation="businessConversation"
                  :seat-aftercare-intent="seatAftercareIntent"
                  :refresh-key="reloadEpoch"
                  :model-selection="activeRun?.result?.decision?.procurement_draft"
                  :explanation="procurementExplanation"
                  :append-question="procurementAppendQuestion"
                  :model-available="modelAvailable"
                  :initial-revision-of="selectedUnfinished?.requestId"
                  :revision-draft="!selectedUnfinished ? revisionDraft : undefined"
                  :blocked-target="rejectedPreview?.target ?? rejectedRevision?.target"
                  :blocked-reason="rejectedPreview?.reason"
                  :initial-correction-id="selectedUnfinished?.correctionId"
                  :retained-count="selectedUnfinished?.retainedCount"
                  :resume-seq="selectedUnfinished?.seq"
                  :run-failed="procurementRunFailed"
                  :busy="writeBlocked || successorRecoveryBlocked || !!pendingActionReason || turnUncertain || !!restoreAttempt"
                  sidepane
                  :draft-target="draftTarget"
                  @draft-available="onDraftAvailable"
                  @append-item="procurementAppendQuestion && send($event)"
                  @draft-dirty="procurementDraftDirty = $event"
                  @draft-conflict="openPane('draft')"
                  @open-draft="openPane('draft')"
                  :run-write="runChildWrite"
                  @conflict="previewConflict"
                  @invalidate-proposal="invalidateProposal"
                  @version-synced="onChildVersionSynced"
                  @changed="handleChildChanged"
                />
                <OnboardingAssistant
                  v-else-if="current.business_type === 'onboarding' && !busy"
                  :key="current.id + ':' + current.version + ':' + assistantRun?.status"
                  :api="api"
                  :conversation="businessConversation"
                  :model-run="assistantRun"
                  sidepane
                  :draft-target="draftTarget"
                  @draft-available="onDraftAvailable"
                  :initial-correction-id="selectedUnfinished?.correctionId"
                  :retained-count="selectedUnfinished?.retainedCount"
                  :resume-seq="selectedUnfinished?.seq"
                  @changed="handleChildChanged"
                  @select="emit('select', $event)"
                  @select-correction="updateOnboardingCorrection($event)"
                />
                <p v-else-if="busy" class="muted" role="status">
                  正在核对当前办理记录，请稍候。
                </p>
                <p v-else class="muted">
                  此业务的助手字段编辑将在后续业务阶段接通；可恢复已通过 API
                  保存的方案，或进入原办理流程。
                </p>
                <button
                  type="button"
                  class="quiet-btn"
                  data-testid="assistant-open-draft"
                  v-if="!purchaseWithdrawn && !seatAftercareIntent"
                  :aria-expanded="paneVisible && !showingProposal"
                  @click="openPane('draft', $event)"
                >
                  {{ childDraftSignal || proposal ? '编辑草稿' : '改用表单填写' }}
                </button>
                <button v-if="modelAvailable !== false" type="button" class="link-btn" :disabled="busy" @click="emit('open', current.business_type)">
                  进入原办理流程
                </button>
              </div>
            </article>

          </template>

          <div v-else-if="!conversationId" class="start" :aria-busy="busy">
            <section v-if="inquiryHistory.length" aria-label="采购咨询记录">
              <template v-for="({text, mode, answer, inquiry}, index) in inquiryHistory" :key="index">
                <article class="turn me">
                  <div class="who"><b>我</b></div>
                  <div class="say"><p>{{ text }}</p></div>
                </article>
                <article class="turn" :data-latest="index === inquiryHistory.length - 1 ? '' : undefined">
                  <div class="who"><b>助手</b></div>
                  <div class="say" :role="index === inquiryHistory.length - 1 ? 'status' : undefined">
                    <template v-if="answer?.status === 'intake_reply'">
                      <p>{{ answer.message }}</p>
                      <div v-if="entryPending.length && index === inquiryHistory.length - 1 && answer.options?.length" data-testid="explanation-ask" class="choices">
                        <button
                          v-for="opt in answer.options"
                          :key="opt.value"
                          type="button"
                          class="choice-btn"
                          :disabled="busy"
                          @click="chooseEntryOption(opt)"
                        >{{ opt.label }}</button>
                      </div>
                    </template>
                    <template v-else-if="answer?.status === 'other_business'">
                      <template v-if="answer.routing.kind === 'elsewhere'">
                        <p>{{ answer.message || (answer.routing.target === 'refund' ? '退款在采购工作区办理：打开原采购申请，使用退款表单。' : '取消在原申请详情里办理。') }}</p>
                        <a v-if="answer.routing.target === 'refund'" href="#/workspace/procurement">去采购工作区</a>
                        <a v-else href="#/workspace/requests">查看申请</a>
                      </template>
                      <template v-else-if="answer.routing.kind === 'business' && answer.routing.business && businessIds.includes(answer.routing.business)">
                        <p v-if="answer.routing.second && businessIds.includes(answer.routing.second)">
                          {{ answer.message || `这句话涉及${labels[answer.routing.business]}和${labels[answer.routing.second]}，先办哪件？` }}
                        </p>
                        <p v-else>
                          <template v-if="!(answer.routing.can_start && canStart(answer.routing.business))">这是{{ labels[answer.routing.business] }}的事，当前身份无权办理。</template>
                          <template v-else>这是{{ labels[answer.routing.business] }}的事。{{ answer.message && !answer.message.includes(`这是${labels[answer.routing.business]}的事`) ? ` ${answer.message}` : '' }}</template>
                        </p>
                        <div v-if="(answer.routing.can_start && canStart(answer.routing.business)) || (answer.routing.second && businessIds.includes(answer.routing.second))" class="choices">
                          <button
                            v-if="answer.routing.can_start && canStart(answer.routing.business)"
                            type="button"
                            class="quiet-btn"
                            :disabled="busy"
                            @click="startRoutedBusiness(answer.routing.business, text, mode)"
                          >开始办理{{ labels[answer.routing.business] }}</button>
                          <span v-else-if="answer.routing.second" class="muted">{{ labels[answer.routing.business] }}：当前身份无权办理。</span>
                          <template v-if="answer.routing.second && businessIds.includes(answer.routing.second)">
                            <button
                              v-if="answer.routing.can_start_second !== false && canStart(answer.routing.second)"
                              type="button"
                              class="quiet-btn"
                              :disabled="busy"
                              @click="startRoutedBusiness(answer.routing.second, text, mode)"
                            >开始办理{{ labels[answer.routing.second] }}</button>
                            <span v-else class="muted">{{ labels[answer.routing.second] }}：当前身份无权办理。</span>
                          </template>
                        </div>
                      </template>
                      <p v-else>{{ answer.message || '没认出要办哪件事，可以直接选下面的业务。' }}</p>
                    </template>
                    <InquiryResult v-if="inquiry" :inquiry="inquiry" v-slot="item">
                      <button v-if="!answer && inquiry === latestInquiry && inquiry.status === 'found' && inquiry.topic === 'directory_price' && 'items' in inquiry"
                        type="button" class="quiet-btn" :disabled="busy" :aria-pressed="inquiryItem === item.item_id"
                        @click="selectInquiryItem(item.item_id)">选择{{ item.name }}</button>
                    </InquiryResult>
                    <button v-if="!answer && inquiry && inquiry === latestInquiry && hasInquiryPrices" type="button" class="quiet-btn"
                      :disabled="busy || !canStart('procurement') || (!inquiryItem && !entryStart?.explicitButton)" @click="routeEntry(true)">开始办理采购</button>
                  </div>
                </article>
              </template>
            </section>
            <form class="composer-card" @submit.prevent="routeEntry()">
              <p class="start-intro">{{ modelAvailable === false ? '采购咨询或办理' : '直接说要办的事。也可以先选下面的业务。' }}</p>
              <textarea v-model="entryText" :aria-label="modelAvailable === false ? '采购咨询或办理' : '直接说要办的事'" maxlength="4000" :disabled="busy || !!entryRecovery" @keydown="submitComposerShortcut" />
              <div class="composer-bar">
                <div class="composer-tools"><ThinkingModeToggle /></div>
                <button type="submit" class="primary-btn composer-send" :disabled="busy || !!entryRecovery || !entryText.trim()">发送</button>
                <p v-if="busy || entryRecovery" class="composer-status saved-note" role="status">
                  {{ busy ? '当前操作正在处理，请稍候。' : '请先核对会话保存结果。' }}
                </p>
              </div>
            </form>
            <div v-if="entryRecovery" role="group" aria-label="恢复会话保存">
              <button type="button" class="quiet-btn" :disabled="busy" @click="retryEntryStart">重试保存会话</button>
              <button v-if="entryRecovery.sid" type="button" class="quiet-btn" :disabled="busy" @click="openCreatedConversation">打开已创建会话</button>
            </div>
            <p v-if="entryNotice" role="status">{{ entryNotice }}</p>
            <p v-if="modelAvailable === false" class="start-intro">
              先选业务，开始后再说明要办的事。查证只读数据，提交前由你确认。
            </p>
            <div v-if="routingResult" role="status">
              <span v-if="routingResult.mode === 'test_model'" class="mode">模型替身验证</span>
              <template v-if="routingChoices.length">
                <p>这句话里有两件事：{{ routingChoices.map(id => labels[id]).join('、') }}。先办哪件？</p>
                <button v-for="id in routingChoices" :key="id" type="button" :disabled="busy || !canStart(id)" @click="chooseRouting(id)">{{ labels[id] }}</button>
                <p v-if="routingClarification">请单独说明{{ labels[routingClarification] }}要办的事项和涉及人员，再发送。</p>
                <p v-else-if="routingResult.can_scope_choice !== true">暂时无法确定各事项的人员和条件分别是什么。</p>
              </template>
              <p v-else-if="routingResult.kind === 'business' && !routingResult.can_start">这是{{ labels[routingResult.business as BusinessType] }}的事，当前身份无权办理。</p>
              <template v-else-if="routingResult.kind === 'elsewhere'">
                <template v-if="routingResult.target === 'refund'">
                  <p>退款在采购工作区办理：打开原采购申请，使用退款表单。</p>
                  <a href="#/workspace/procurement">去采购工作区</a>
                </template>
                <template v-else>
                  <p>取消在原申请详情里办理。</p>
                  <a href="#/workspace/requests">查看申请</a>
                </template>
              </template>
              <template v-else-if="routingResult.kind === 'policy' && policySearch">
                <p v-if="'message' in policySearch">{{ policySearch.message }}</p>
                <template v-else>
                  <p>找到以下制度原文：</p>
                  <EvidenceExcerpt :evidence="policySearch.items" />
                </template>
              </template>
              <p v-else-if="routingResult.kind === 'unsupported'">助手办理入职、采购、离职、转岗四类事项，这件事不在其中。</p>
              <p v-else-if="routingResult.kind === 'unknown'">没认出要办哪件事，可以直接选下面的业务。</p>
            </div>
            <div class="biz" role="radiogroup" aria-label="业务类型">
              <button
                v-for="id in businessIds"
                :key="id"
                type="button"
                role="radio"
                :aria-checked="business === id"
                :data-business="id"
                :disabled="busy || !canStart(id)"
                @click="picked = id"
              >
                <b>{{ labels[id] }}</b
                ><span>{{
                  canStart(id)
                    ? businessHints[id]
                    : "当前身份没有这项办理资格，或能力尚未确认"
                }}</span>
              </button>
            </div>
          </div>
          <p v-else-if="busy" class="muted" role="status">正在读取对话。</p>
          <section
            class="activity"
            aria-label="活动区"
            :data-latest="current?.submissions.length ? '' : undefined"
          >
            <details
              v-for="s in current?.submissions || []"
              :key="s.business_key"
              class="followup-collapse"
            >
              <summary>提交后跟进 · 申请单号 {{ s.request_ref.id }}（点击展开进度与解释）</summary>
              <FollowupPanel :api="api" :session-id="current.id" :request-ref="s.request_ref" :thinking-mode="thinkingMode" />
            </details>
            <div v-for="r in procurementResults.filter((x: any) => x.business_type !== 'procurement')" :key="r.id">
              <p>原入职申请状态：{{ ({succeeded: '已完成', awaiting_approval: '等待原关口批准', approved: '已批准，等待执行或生效', queued: '已批准，等待执行或生效', blocked: '执行受阻，需核对', cancelled: '原申请已停止，保留实际效果'} as Record<string,string>)[r.status] || r.status }} · 当前职责 {{ r.current_gate || '见原申请办理记录' }}</p>
              <p>真实执行成功 {{ r.execution?.steps?.filter((s: any) => s.status === 'succeeded').length || 0 }} 步；未核验的资源不报告交付。</p>
            </div>
            <ProcurementOutcome
              v-for="r in procurementResults.filter((r: any) => !r.business)"
              :key="r.id"
              :result="r.procurement_result"
            />
            <p v-for="s in current?.submissions || []" :key="'link-' + s.business_key" class="linked">
              已关联申请
              <a :href="requestHref(s.request_ref)">{{ s.request_ref.id }}</a>
            </p>
            <details v-if="events.length" class="events">
              <summary>办理记录（{{ events.length }} 条）</summary>
              <ol>
                <li v-for="event in events" :key="event.cursor">
                  {{ eventLabels[event.kind] || "办理记录已更新" }}
                </li>
              </ol>
            </details>
            <p v-else class="muted">
              尚无助手查证活动。保存需求和方案后会显示真实事件。
            </p>
          </section>
        </div>
      </div>

      <form v-if="current" class="conv-foot" :data-conversation-id="current.id" @submit.prevent="send()">
        <div class="col">
          <div class="composer-card">
            <label class="sr-only" for="assistant-input">描述需求</label>
            <textarea
              id="assistant-input"
              v-model="content"
              maxlength="4000"
              :disabled="busy"
              placeholder="说明要办的事。不要填写账号口令；邮箱、电话会自动脱敏。"
              @keydown="submitComposerShortcut"
            />
            <div class="composer-bar">
              <div class="composer-tools">
                <ThinkingModeToggle />
                <button
                  type="button"
                  class="quiet-btn"
                  :disabled="!!investigateReason"
                  :aria-describedby="investigateReason ? 'assistant-investigate-block' : undefined"
                  @click="investigate"
                >查证本轮需求</button>
                <button
                  type="button"
                  class="quiet-btn"
                  :disabled="!!turnBlockedReason"
                  :aria-describedby="turnBlockedReason ? 'assistant-save-send-block' : undefined"
                  @click="turn"
                >保存本轮需求</button>
              </div>
              <button
                type="submit"
                class="primary-btn composer-send"
                :disabled="!!turnBlockedReason"
                :aria-describedby="turnBlockedReason ? 'assistant-save-send-block' : undefined"
              >发送并查证</button>
              <div v-if="investigateReason || turnBlockedReason || (canInvestigate && !latestInvestigated && !proposal)" class="composer-status" role="status">
                <span v-if="canInvestigate && !latestInvestigated && !proposal" class="saved-note">最新一轮已保存，还没查证</span>
                <span v-if="investigateReason" id="assistant-investigate-block" class="saved-note">{{ investigateReason }}</span>
                <span v-if="turnBlockedReason" id="assistant-save-send-block" class="saved-note">{{ turnBlockedReason }}</span>
              </div>
            </div>
          </div>
        </div>
      </form>
      <div v-else-if="!conversationId" class="conv-foot">
        <div class="col">
          <div class="row">
            <button
              type="button"
              class="primary-btn"
              :disabled="busy || !business"
              @click="create"
            >
              新建办理会话
            </button>
          </div>
        </div>
      </div>
    </section>

    <aside v-if="paneVisible" ref="pane" class="assistant-pane" @keydown.esc.stop="closePane">
      <section v-if="!showingProposal" class="sheet" :aria-label="seatAftercareIntent === 'seat_refund' ? '退款申请详情' : '草稿区'">
        <div class="sheet-head">
          <h2 class="pane-heading" tabindex="-1">{{ seatAftercareIntent === 'seat_refund' ? '退款申请详情' : `${shortBusinessLabels[current.business_type as BusinessType]}草稿 · 未提交` }}</h2>
          <div class="pane-actions">
            <button v-if="proposal" type="button" class="quiet-btn" @click="showSheet">返回当前方案</button>
            <button type="button" class="quiet-btn" @click="closePane">收起</button>
          </div>
        </div>
        <div class="sheet-body draft-body">
          <div ref="draftTarget"></div>
        </div>
      </section>
      <section v-else class="sheet" aria-label="方案区">
        <template v-if="proposal">
          <div class="sheet-head">
            <div>
              <h2 class="pane-heading" tabindex="-1">办理单（方案版本 {{ proposal.revision }}）</h2>
              <span class="rev">{{ sheetTitles[current.business_type as BusinessType] }}</span>
            </div>
            <div class="pane-actions">
              <button type="button" class="quiet-btn" @click="openPane('draft', $event)">{{ seatAftercareIntent === 'seat_refund' ? '退款申请详情' : '修改草稿' }}</button>
              <button type="button" class="quiet-btn" @click="closePane">收起</button>
            </div>
          </div>
          <div class="sheet-body">
            <p v-if="sheetState" class="state" :class="sheetState.tone">
              {{ sheetState.text }}
            </p>
            <template v-if="proposal.preview.manifest">
              <p
                v-if="proposal.preview.manifest.department_id || proposal.request.department_id"
                class="sheet-note"
              >
                归属部门：{{ proposal.preview.manifest.department_id || proposal.request.department_id }}
              </p>
              <table class="items">
                <thead>
                  <tr>
                    <th>商品</th>
                    <th>单价</th>
                    <th>数量</th>
                    <th>金额</th>
                  </tr>
                </thead>
                <tbody>
                  <template
                    v-for="item in proposal.preview.manifest.items"
                    :key="item.item_id"
                  >
                    <tr class="main">
                      <td>{{ item.name }}</td>
                      <td class="num">{{ money(item.unit_price_cents) }}</td>
                      <td class="num">{{ item.quantity }}</td>
                      <td class="num">{{ money(item.total_cents) }}</td>
                    </tr>
                    <tr class="desc">
                      <td colspan="4">
                        <template v-if="current.business_type === 'procurement' && item.assignee_ids.length < item.quantity">
                          新购 {{ item.quantity }} 席，拟指定 {{ item.assignee_ids.length }} 席<template v-if="item.assignee_ids.length">（{{ item.assignee_ids.join("、") }}）</template>，待分配 {{ item.quantity - item.assignee_ids.length }} 席。{{ item.vendor }}。
                        </template>
                        <template v-else>
                          新购，{{ item.vendor }}。使用人
                          {{
                            item.assignee_ids.join("、") ||
                            (
                              proposal.request.target_person_ids ||
                              proposal.request.onboarding_person_ids ||
                              []
                            ).join("、") ||
                            "尚未指定"
                          }}。
                        </template>报价有效至 {{ time(item.valid_until) }}
                      </td>
                    </tr>
                  </template>
                  <template
                    v-for="item in proposal.preview.manifest.reused_licenses"
                    :key="'reuse-' + item.order_id"
                  >
                    <tr class="main">
                      <td>{{ item.item_id }}</td>
                      <td class="num">复用</td>
                      <td class="num">{{ item.quantity }}</td>
                      <td class="num">{{ money(0) }}</td>
                    </tr>
                    <tr class="desc">
                      <td colspan="4">
                        复用原许可，本次零扣款。来源订单 {{ item.order_id }}。使用人
                        {{ item.assignee_ids.join("、") }}。有效至
                        {{
                          item.valid_until
                            ? time(item.valid_until)
                            : "未知，需核对原许可"
                        }}
                      </td>
                    </tr>
                  </template>
                </tbody>
                <tfoot>
                  <tr>
                    <th colspan="3">本次应付</th>
                    <td class="num">
                      {{ money(proposal.preview.manifest.total_cents) }}
                    </td>
                  </tr>
                </tfoot>
              </table>
              <p v-if="proposal.preview.manifest.paid_cents !== undefined" class="sheet-note">
                原收据已付
                {{ money(proposal.preview.manifest.paid_cents) }}；本次剩余应付
                {{
                  money(proposal.preview.manifest.remaining_payable_cents)
                }}；审批聚合口径
                {{ money(proposal.preview.manifest.approval_total_cents) }}。
              </p>
            </template>
            <div v-if="proposal.preview.onboarding" class="sheet-note">
              <p>目标人员：{{ proposal.request.target_person_ids.join('、') }} · 岗位 {{ proposal.preview.onboarding.job_role }} · 模板 v{{ proposal.preview.onboarding.template_version }}</p>
              <p>生效时间 {{ time(proposal.preview.onboarding.effective_at) }} · 权限截止 {{ time(proposal.preview.onboarding.access_expires_at) }}（Asia/Shanghai）</p>
              <p v-if="proposal.preview.onboarding.future_effective">尚未到生效时间：批准后仍等待，生效前不创建账号或授权。</p>
              <p>HR 事实 {{ proposal.preview.onboarding.hr_records.map((r: any) => r.confirmed_by + ' / v' + r.version).join('、') }}；主管与高危安全职责沿原关口办理。</p>
            </div>
            <div v-if="proposal.preview.personnel" class="sheet-note">
              <p>查证建议 {{ proposal.preview.personnel.operation }} · 原盘点 {{ proposal.preview.personnel.snapshot_id }}</p>
              <p>模型轮次 {{ proposal.request.model_source?.turn_key }} · 依据 {{ proposal.preview.personnel.evidence.join('、') }}</p>
              <p v-if="proposal.request.access_expires_at">授权到期 {{ time(proposal.request.access_expires_at) }}（Asia/Shanghai），到期沿原 grant 任务精确回收。</p>
              <ul><li v-for="r in proposal.request.suggested_recipients" :key="r.system + r.resource_id">{{ r.system }} / {{ r.resource_id }} → {{ r.person_id }}，等待原职责确认</li></ul>
            </div>
            <dl class="facts">
              <div v-for="[key, value] in displayFields" :key="key">
                <dt>{{ fieldLabels[key] }}</dt>
                <dd>{{ valueLabel(key, value) }}</dd>
              </div>
              <div v-if="proposal.preview.manifest">
                <dt>审批</dt>
                <dd>
                  {{
                    proposal.preview.manifest.high_amount
                      ? "主管后独立财务复核"
                      : "合格主管审批"
                  }}
                  <small v-if="proposal.preview.manifest.threshold_cents !== undefined"
                    >整单达到
                    {{ money(proposal.preview.manifest.threshold_cents) }}
                    起需独立财务复核<template
                      v-if="proposal.preview.manifest.policy_version"
                      >，制度版本
                      {{ proposal.preview.manifest.policy_version }}</template
                    ></small
                  >
                </dd>
              </div>
              <div>
                <dt>方案有效期</dt>
                <dd>{{ time(proposal.expires_at) }}</dd>
              </div>
              <div v-if="proposal.previous_revision">
                <dt>版本变化</dt>
                <dd>
                  相对版本 {{ proposal.previous_revision }} 变化：{{
                    proposal.changed_fields
                      .map((key: string) => fieldLabels[key] || "办理信息")
                      .join("、") || "无业务字段变化"
                  }}
                </dd>
              </div>
            </dl>
            <p class="sheet-note">
              {{
                proposal.preview.effects ||
                (proposal.preview.full_plan_preview_ready
                  ? "完整采购预演已完成；财务信息按权限交独立财务复核。"
                  : "等待业务预演")
              }}
            </p>
            <details class="hist">
              <summary>版本记录</summary>
              <div class="hist-buttons">
                <button
                  v-for="p in current.proposals"
                  :key="p.revision"
                  type="button"
                  class="quiet-btn"
                  :disabled="busy"
                  @click="history(p.revision)"
                >
                  查看版本 {{ p.revision }}
                </button>
              </div>
              <p>
                摘要
                <small class="assistant-digest">{{ proposal.proposal_digest }}</small>
              </p>
            </details>
          </div>
          <div class="sheet-foot">
            <div
              class="sign"
              :style="{
                gridTemplateColumns:
                  'repeat(' + (gates.length + 1) + ', minmax(0, 1fr))',
              }"
            >
              <div :class="sheetState?.tone">
                <p class="role">申请人</p>
                <p class="name">你</p>
                <p class="st">
                  {{
                    proposalSubmitted
                      ? "已确认并提交"
                      : proposal.confirmation_id
                        ? "已确认，待提交"
                        : proposal.available
                          ? "待你确认"
                          : "需重新生成方案"
                  }}
                </p>
              </div>
              <div v-for="gate in gates" :key="gate.role">
                <p class="role">{{ gate.role }}</p>
                <p class="name">{{ gate.note }}</p>
                <p class="st">
                  {{ proposalSubmitted ? "已送达，进度见办理记录" : "你提交后送达" }}
                </p>
              </div>
            </div>
            <p class="foot-note">
              {{
                proposal.preview.manifest
                  ? "你确认时不下单、不扣款；审批通过后才由系统付款并交付，结果以供应方收据为准。"
                  : "确认只发起原流程；后续审批和办理沿原关口进行。"
              }}
            </p>
            <div class="act">
              <template v-if="proposalSubmitted">
                <a
                  v-if="submittedRef"
                  class="primary-btn"
                  :href="requestHref(submittedRef)"
                  >打开申请详情</a
                >
                <button
                  v-if="current.business_type !== 'procurement'"
                  type="button"
                  class="quiet-btn"
                  :disabled="busy || !proposal.confirmation_id"
                  @click="confirmAndSubmit"
                >
                  提交或恢复原确认申请
                </button>
              </template>
              <template v-else>
                <button
                  v-if="current.business_type !== 'procurement'"
                  type="button"
                  class="primary-btn"
                  :disabled="
                    writeBlocked || !!proposalRejection || (!proposal.available && !proposal.confirmation_id)
                  "
                  @click="confirmAndSubmit"
                >
                  {{
                    proposal.confirmation_id
                      ? "提交或恢复原确认申请"
                      : "确认并提交"
                  }}
                </button>
                <p
                  v-if="!proposal.available && (current.business_type === 'procurement' || !proposal.confirmation_id)"
                  class="why"
                >
                  方案已失效。保存新需求或重新生成方案后才能确认。
                </p>
              </template>
            </div>
          </div>
        </template>
      </section>
    </aside>
  </div>
</template>
