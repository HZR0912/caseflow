<script setup lang="ts">
import { computed, ref, onBeforeUnmount, watch } from "vue";
import { assistantErrorMessage, classifyAssistantError, type AssistantErrorContext } from "./assistantErrors";
import { money } from "./money";
import SeatRebindForm from './SeatRebindForm.vue';
import SeatRefundForm from './SeatRefundForm.vue';
const props = defineProps<{
  api: (path: string, init?: RequestInit) => Promise<any>;
  conversation: any;
  seatAftercareIntent?: 'seat_rebind' | 'seat_refund';
  modelSelection?: any;
  explanation?: any;
  appendQuestion?: string;
  // false 表示当前环境没有可用模型；页面顶部会提示改用工作台，这里不再提示”查证后给出建议”。
  modelAvailable?: boolean;
  // true 表示最新一次查证失败（status 不是 completed 或 decision 为空，且有 reason）；
  // 展开表单并显示失败提示，不显示”查证后给出建议”。
  runFailed?: boolean;
  initialRevisionOf?: string;
  revisionDraft?: {parent_id: string; item_id: string; purpose: string; target_quantity: number; payment_proof?: string};
  blockedTarget?: string;
  blockedReason?: string;
  initialCorrectionId?: string;
  retainedCount?: number;
  resumeSeq?: number;
  refreshKey?: number;
  busy?: boolean;
  runWrite?: (action: () => Promise<void>) => Promise<void>;
  sidepane?: boolean;
  draftTarget?: HTMLElement | null;
}>();
const emit = defineEmits<{
  changed: [];
  "append-item": [itemId: string];
  "draft-available": [available: boolean];
  "draft-dirty": [dirty: boolean];
  "draft-conflict": [];
  "open-draft": [];
  conflict: [error: unknown, context: AssistantErrorContext];
  "invalidate-proposal": [];
  "version-synced": [
    payload: { conversationId: string; version: number; revision?: number | null },
  ];
}>();
const options = ref<any>(null),
  error = ref(""),
  localBusy = ref(false);
const optionsVersion = ref<number>();
const busy = computed(() => Boolean(props.busy) || localBusy.value);
const purpose = ref(""),
  exception = ref(""),
  revisionOf = ref("");
type DraftLine = { line_id?: string; item_id: string; quantity: number | null; assignee_ids: string[]; reuse: boolean };
type UpdateLine = { op: 'update'; line_id: string; item_id?: string; quantity?: number; assignee_ids?: string[]; reuse?: false };
type AddLine = { op: 'add'; item_id: string; quantity: number; assignee_ids: string[]; reuse?: boolean };
type LineEdit = UpdateLine | AddLine | { op: 'remove'; line_id: string };
type LineCommand = { edits: LineEdit[]; purpose?: string };
type Action = 'save' | 'preview' | 'suggestion' | 'retry';
const emptyLine = (reuse = true): DraftLine => ({item_id: '', quantity: 1, assignee_ids: [], reuse});
const stableId = (value: unknown): string | undefined =>
  typeof value === 'string' && /^L[1-9][0-9]{0,17}$/.test(value) ? value : undefined;
function reuseMode(line: any): 'required' | 'preferred' | 'none' {
  if (line?.reuse === 'required' || line?.reuse_mode === 'required' ||
      line?.shortfall_policy === 'block' || line?.hard_condition === true) return 'required';
  if (line?.reuse === true || line?.reuse === 'preferred' || line?.reuse_mode === 'preferred') return 'preferred';
  return 'none';
}
const normalizeLine = (line: any): DraftLine => ({
  line_id: stableId(line.line_id),
  item_id: line.item_id ?? '', quantity: line.quantity_pending ? null : line.quantity ?? null,
  assignee_ids: [...(line.assignee_ids ?? [])], reuse: reuseMode(line) !== 'none',
});
const lines = ref<DraftLine[]>([emptyLine()]);
function snapshot() {
  return {lines: lines.value.map(normalizeLine), purpose: purpose.value, exception: exception.value, revisionOf: revisionOf.value};
}
type DraftSnapshot = ReturnType<typeof snapshot>;
const source = ref<"model" | "draft" | "text">("text");
const choiceEdited = ref(false);
const selfSelected = ref(false);
const choices = () => ({source: source.value, choiceEdited: choiceEdited.value, selfSelected: selfSelected.value});
const baseline = ref<DraftSnapshot>();
const baselineChoices = ref(choices());
const conflictingDraft = ref<{ remote: DraftSnapshot; local: DraftSnapshot }>();
const same = (a: unknown, b: unknown) => JSON.stringify(a) === JSON.stringify(b);
const dirty = computed(() => !!baseline.value && (!same(snapshot(), baseline.value) || !same(choices(), baselineChoices.value)));
const uncertainWrite = ref(false);
const sentDraft = ref<DraftSnapshot>();
const successorBoundary = computed(() => props.conversation.successor_discarded_since_version ?? 0);
const liveSuccessor = computed(() => {
  const draft = props.conversation.active_successor;
  return draft?.draft_version > successorBoundary.value ? draft : null;
});
const successorAnchor = computed(() => liveSuccessor.value &&
  props.conversation.turns.find((turn: any) => turn.turn_key === liveSuccessor.value.draft_turn_key));
const hasSuccessorProjection = computed(() => !!props.conversation.submissions?.length &&
  Object.hasOwn(props.conversation, 'active_successor'));
const successorReadOnly = computed(() => (successorBoundary.value > 0 || hasSuccessorProjection.value) && !successorAnchor.value);
const draftBlockReason = computed(() => busy.value ? '正在核对当前操作，请稍候。'
  : uncertainWrite.value ? '原写入结果待核对，请按原键重试。'
  : successorReadOnly.value ? '当前没有可办理的后继草稿。'
  : conflictingDraft.value ? '请先核对本地编辑与最新已保存稿。' : '');
const draftBlocked = computed(() => !!draftBlockReason.value);
const canDiscard = computed(() => !busy.value && !uncertainWrite.value && (
  !!conflictingDraft.value || (dirty.value && !same(snapshot(), sentDraft.value))
));
watch(dirty, value => emit('draft-dirty', value));
watch(() => !!conflictingDraft.value, value => { if (value) emit('draft-conflict'); });
function applySnapshot(draft: DraftSnapshot) {
  lines.value = draft.lines.map(normalizeLine);
  purpose.value = draft.purpose;
  exception.value = draft.exception;
  revisionOf.value = draft.revisionOf;
}
function reconcileDraft(previous: DraftSnapshot, remote: DraftSnapshot, local: DraftSnapshot) {
  let conflicts = false;
  function merge<T>(before: T, latest: T, edited: T): T {
    if (same(edited, before)) return latest;
    if (!same(latest, before) && !same(edited, latest)) conflicts = true;
    return edited;
  }
  function mergeLine(before: DraftLine, latest: DraftLine, edit: DraftLine) {
    return {...latest,
      item_id: merge(before.item_id, latest.item_id, edit.item_id),
      quantity: merge(before.quantity, latest.quantity, edit.quantity),
      assignee_ids: merge(before.assignee_ids, latest.assignee_ids, edit.assignee_ids),
      reuse: merge(before.reuse, latest.reuse, edit.reuse),
    };
  }
  // Merge stable rows by ID, including duplicates and pending items. Legacy forms still use the append-only prefix.
  const numbered = [previous, remote].every(draft => draft.lines.every(line => line.line_id));
  const prefixIntact = previous.lines.every((line, index) => line.item_id &&
    line.item_id === remote.lines[index]?.item_id && line.item_id === local.lines[index]?.item_id);
  const mergedLines = numbered ? (() => {
    const before = new Map(previous.lines.map(line => [line.line_id, line]));
    const edited = new Map(local.lines.map(line => [line.line_id, line]));
    const latest = new Set(remote.lines.map(line => line.line_id));
    const result = remote.lines.flatMap(line => {
      const old = before.get(line.line_id), edit = edited.get(line.line_id);
      if (old && edit) return [mergeLine(old, line, edit)];
      if (old && !edit) { if (!same(line, old)) conflicts = true; return []; }
      return [line];
    });
    for (const line of local.lines) {
      if (!line.line_id) {
        if (line.item_id && result.some(row => row.item_id === line.item_id)) conflicts = true;
        result.push(line);
        continue;
      }
      const old = before.get(line.line_id);
      if (!latest.has(line.line_id) && (!old || !same(old, line))) {
        conflicts = true;
        result.push(line);
      }
    }
    if (!result.length && remote.lines.length) conflicts = true;
    return result;
  })() : prefixIntact ? remote.lines.map((line, index) => {
    const before = previous.lines[index];
    if (!before) return merge(undefined, line, local.lines.slice(previous.lines.length).find(edit => edit.item_id === line.item_id)) ?? line;
    const edit = local.lines[index];
    return {...line,
      quantity: merge(before.quantity, line.quantity, edit.quantity),
      assignee_ids: merge(before.assignee_ids, line.assignee_ids, edit.assignee_ids),
      reuse: merge(before.reuse, line.reuse, edit.reuse),
    };
  }).concat(local.lines.slice(previous.lines.length).filter(edit => !remote.lines.some(line => line.item_id === edit.item_id)))
    : merge(previous.lines, remote.lines, local.lines);
  const merged = {
    lines: mergedLines,
    purpose: merge(previous.purpose, remote.purpose, local.purpose),
    exception: merge(previous.exception, remote.exception, local.exception),
    revisionOf: merge(previous.revisionOf, remote.revisionOf, local.revisionOf),
  };
  applySnapshot(merged);
  conflictingDraft.value = conflicts ? {remote, local: merged} : undefined;
}
function discardLocalDraft() {
  const latest = conflictingDraft.value?.remote ?? baseline.value;
  if (!latest || !canDiscard.value) return;
  baseline.value = latest;
  discardRevision = revisionOf.value !== latest.revisionOf ? latest.revisionOf : undefined;
  applySnapshot(latest);
  source.value = baselineChoices.value.source;
  choiceEdited.value = baselineChoices.value.choiceEdited;
  selfSelected.value = baselineChoices.value.selfSelected;
  resolvedAppendAsk.value = undefined;
  conflictingDraft.value = undefined;
  setStockPlan(options.value?.version === props.conversation.version ? options.value?.stock_plan : null);
  attempt = null;
  sentDraft.value = undefined;
  savedNotice.value = '';
  error.value = '';
}
function keepLocalDraft() {
  const conflict = conflictingDraft.value;
  if (!conflict || busy.value || uncertainWrite.value) return;
  baseline.value = conflict.remote;
  applySnapshot(conflict.local);
  conflictingDraft.value = undefined;
}
// 建议来源为模型或已保存草稿；按文字关键词匹配仅用于表单预填。
// 表单是兜底：建议完整或只差一次点选时收起；建议缺项且无法点选时自动展开。
const formOpen = ref(false);
const rejectedTarget = ref("");
const savedPayment = ref<{parent: string; proof: string}>();
const targetKey = computed(() => JSON.stringify([revisionOf.value, lines.value.map(l => [l.item_id, l.quantity])]));
const exceedsReviewedCapacity = computed(() => rejectedTarget.value === targetKey.value || props.blockedTarget === targetKey.value);
const sourceLabels = {
  model: "模型建议",
  draft: "已保存的草稿",
  text: "待生成内容",
};
const batchMode = computed(() => !!options.value?.onboarding_batch);
const requirement = computed(() => props.conversation.requirement_state ?? options.value?.requirement_state);
const ordinary = computed(() => !!requirement.value && !batchMode.value && !revisionOf.value);
const unresolved = computed(() => ordinary.value && !!requirement.value.ask);
const structuredLines = computed<DraftLine[]>(() => ordinary.value ? requirement.value.lines ?? [] : []);
const legacySingleQuantity = computed(() => ordinary.value && !Array.isArray(requirement.value.lines) && requirement.value.quantity != null);
const incompatibleLines = computed(() => (legacySingleQuantity.value && lines.value.length !== 1) ||
  structuredLines.value.some((line, index) => line.item_id && line.item_id !== lines.value[index]?.item_id));
function numberedRows(state: any): any[] {
  if (!state) return [];
  if (Array.isArray(state.lines)) return state.lines;
  const saved = state.draft?.lines ?? [];
  const selected = state.line_id ? [{...saved[0], ...state}] : saved;
  return state.pending_line?.line_id && !selected.some((line: any) => line.line_id === state.pending_line.line_id)
    ? [...selected, {...state.pending_line, item_id: null}] : selected;
}
const serverRows = computed(() => numberedRows(options.value?.requirement_state ?? requirement.value));
const managedForm = computed(() => options.value?.line_edit_allowed === true && ordinary.value &&
  !props.conversation.submissions.length && !(props.conversation.active_since_version > 0) &&
  !successorReadOnly.value && !liveSuccessor.value && serverRows.value.length > 0 &&
  new Set(serverRows.value.map(line => stableId(line.line_id))).size === serverRows.value.length &&
  serverRows.value.every(line => stableId(line.line_id)));
const hardReuse = (line: DraftLine, index: number) => reuseMode(managedForm.value
  ? serverRows.value.find(row => row.line_id === line.line_id)
  : structuredLines.value[index] ?? (ordinary.value && index === 0 ? requirement.value : null)) === 'required';
const lineChanges = computed(() => {
  const before = baseline.value;
  if (!managedForm.value || !before) return false;
  return !same(lines.value.map(normalizeLine), before.lines) || purpose.value.trim() !== before.purpose.trim();
});
const prepared = ref<any>(null);
const preparedFor = ref<{ conversationId: string; draft: DraftSnapshot; budget: number | null; version: number; displayedVersion: number }>();
function setStockPlan(plan: any = null) {
  prepared.value = plan;
  preparedFor.value = undefined;
}
function setPreparedResult(result: any, version: number) {
  prepared.value = {...result, request: undefined};
  preparedFor.value = {conversationId: props.conversation.id, draft: snapshot(), budget: requirement.value?.budget_cents ?? null,
    version, displayedVersion: props.conversation.version};
}
const savedNotice = ref("");
const seatsPending = computed(() => lines.value.reduce(
  (total, line) => total + Math.max(0, Number(line.quantity || 0) - new Set(line.assignee_ids).size), 0,
));
const generated = computed(() => !!props.conversation.current_revision);
const nameOf = (id: string) =>
  options.value?.people.find((p: any) => p.id === id)?.display_name || id;
const itemName = (id: string) =>
  options.value?.catalog.find((i: any) => i.item_id === id)?.name || id;
function personLabel(person: any) {
  const name = person.display_name || person.id;
  // 同名时带上编号，不能让人靠顺序猜。
  const homonym =
    options.value.people.filter((p: any) => (p.display_name || p.id) === name)
      .length > 1;
  return homonym
    ? `${name}（${person.department_id} / ${person.id}）`
    : `${name}（${person.department_id}）`;
}
// 与 prepare() 的校验一致：缺哪一项就说哪一项。
const missing = computed(() => {
  const list: string[] = [];
  if (!lines.value.length || lines.value.some((l) => !l.item_id))
    list.push("商品");
  if (
    !batchMode.value &&
    lines.value.some((l) => l.quantity !== l.assignee_ids.length)
  )
    list.push("使用人");
  if (!purpose.value.trim()) list.push("用途");
  return list;
});
const hasSuggestion = computed(
  () =>
    !generated.value &&
    !(props.conversation.submissions.length && !revisionOf.value) &&
    (source.value !== "text" || choiceEdited.value),
);
const complete = computed(() => hasSuggestion.value && previewCheck.value.allowed);
const askAssignee = computed(
  () =>
    hasSuggestion.value &&
    missing.value.join() === "使用人" &&
    lines.value.length === 1 &&
    lines.value[0].quantity === 1 &&
    !lines.value[0].assignee_ids.length &&
    options.value.people.length > 0 &&
    options.value.people.length <= 6,
);
const appendItemChoice = computed(() => {
  const ask = props.explanation?.ask;
  const text = props.conversation.turns.at(-1)?.content ?? '';
  return ask?.type === 'item' && /追加|再(?:加|买|购|采购|购买)|另(?:加|买|购)|顺便/.test(`${ask.question} ${text}`);
});
const savedAppendOptions = computed(() => {
  if (!props.appendQuestion || !options.value || optionsVersion.value !== props.conversation.version) return [];
  const itemIds = new Set(lines.value.map(line => line.item_id).filter(Boolean));
  for (const line of structuredLines.value) if (line.item_id) itemIds.add(line.item_id);
  if (requirement.value?.item_id) itemIds.add(requirement.value.item_id);
  if (itemIds.size >= 5) return [];
  return (options.value.catalog as { item_id: string; name: string }[]).filter(item => !itemIds.has(item.item_id));
});
function chooseSavedAppend(itemId: string) {
  if (!draftBlocked.value && savedAppendOptions.value.some(item => item.item_id === itemId)) emit('append-item', itemId);
}
const resolvedAppendAsk = ref<unknown>();
const itemChoiceLine = computed(() =>
  lines.value.find((line) => !line.item_id) ??
  (!appendItemChoice.value && source.value !== 'draft' && lines.value.length === 1 ? lines.value[0] : undefined),
);
function sidepaneSelfNeedsChoice() {
  return props.sidepane && !!(requirement.value?.self_reference || props.explanation?.self_reference) &&
    !!options.value?.self_id;
}
const localAsk = computed(() => {
  if (generated.value || batchMode.value || props.appendQuestion) return null;
  if (ordinary.value && unresolved.value) return null; // Ordinary turn choices live in the conversation.
  const ask = props.explanation?.ask;
  if (ask?.type === "item" && (resolvedAppendAsk.value === ask || (!itemChoiceLine.value &&
    !(appendItemChoice.value && lines.value.length < 5)))) return null;
  const explicitSelf = sidepaneSelfNeedsChoice() &&
    lines.value.length === 1 && lines.value[0].quantity === 1 && !lines.value[0].assignee_ids.length &&
    options.value?.people.some((p: any) => p.id === options.value.self_id);
  if (explicitSelf && (!ask || ask.type === "person")) {
    const self = options.value.people.find((p: any) => p.id === options.value.self_id);
    return { question: "这一席给谁用？", type: "person", options: [{ value: self.id, label: `${self.id} (${self.department_id})` }] };
  }
  const canPickAssignee = askAssignee.value || (selfSelected.value && options.value?.people.length <= 6);
  if (ask && !(ordinary.value && ask.type === "quantity") &&
      !(ask.type === "person" && !ask.options.length && canPickAssignee))
    return ["item", "quantity", "person"].includes(ask.type) ? ask : null;
  if (canPickAssignee)
    return { question: "这一席给谁用？", type: "person", options: options.value.people.map((p: any) => ({ value: p.id, label: personLabel(p) })) };
  return null;
});
const selfNotice = computed(() => selfSelected.value && lines.value.length === 1 &&
  lines.value[0].quantity === 1 && lines.value[0].assignee_ids.length === 1 &&
  lines.value[0].assignee_ids[0] === options.value?.self_id);
function chooseLocal(value: string | number) {
  const ask = localAsk.value;
  const type = ask?.type;
  if (!type || draftBlocked.value) return;
  if (type === 'item' && appendItemChoice.value) {
    const id = String(value);
    if (lines.value.some(line => line.item_id === id)) return;
    if (itemChoiceLine.value) itemChoiceLine.value.item_id = id;
    else lines.value.push({...emptyLine(!ordinary.value), item_id: id});
    resolvedAppendAsk.value = ask;
    choiceEdited.value = true;
    return;
  }
  const line = type === "item" ? itemChoiceLine.value : lines.value.find(
    (line) => type === "person" && line.assignee_ids.length < (line.quantity ?? 0),
  ) ?? lines.value[0];
  if (!line) return;
  if (type === "item") line.item_id = String(value);
  if (type === "quantity") line.quantity = Number(value);
  if (type === "person") {
    const id = String(value);
    line.assignee_ids = line.quantity === 1 ? [id] : line.assignee_ids.includes(id)
      ? line.assignee_ids.filter((p: string) => p !== id) : [...line.assignee_ids, id];
    selfSelected.value = false;
  }
  choiceEdited.value = true;
}
// 用途可能自带句末标点，拼进句子前去掉，避免出现“。。”。
const purposeText = computed(() =>
  purpose.value.trim().replace(/[。.；;，,！!\s]+$/u, ""),
);
const sentence = computed(
  () =>
    lines.value
      .map(
        (l) =>
          `${itemName(l.item_id) || "商品待选"} ${l.quantity ? `${l.quantity} 席` : "数量待明确"}` +
          (l.assignee_ids.length
            ? `（使用人 ${l.assignee_ids.map(nameOf).join("、")}）`
            : ""),
      )
      .join("；") + (purposeText.value ? `，用途：${purposeText.value}` : ""),
);
let alive = true;
let attempt: any = null;
const root = "/v1/assistant/conversations/";
const post = (body: any) => ({ method: "POST", body: JSON.stringify(body) });
type RevisionEligibility = {id: string; conversationId: string; version: number; refreshKey?: number; allowed: boolean};
const revisionEligibility = ref<RevisionEligibility>();
const checkedRevisions = new Map<string, RevisionEligibility>();
let discardRevision: string | undefined;
const canRevise = computed(() => revisionEligibility.value?.id === revisionOf.value &&
  revisionEligibility.value.conversationId === props.conversation.id &&
  revisionEligibility.value.version === props.conversation.version &&
  revisionEligibility.value.refreshKey === props.refreshKey && revisionEligibility.value.allowed);
const canPrepare = computed(() => revisionOf.value ? canRevise.value : !props.conversation.submissions.length);
const lineLabel = (index: number) => `第 ${index + 1} 项`;
const askReasons: Record<string, string> = {
  item: '请先选择采购商品。', quantity: '请先确认采购数量。', purpose: '请先说明采购用途。',
  assignees: '请先核对使用人名单。', person: '请先确认使用人。', line: '请更正待确认的商品行。',
  condition: '请先明确并核验采购条件。', budget: '请先确认预算上限。',
};
const validQuantity = (quantity: DraftLine['quantity']): quantity is number =>
  quantity != null && Number.isInteger(quantity) && quantity >= 1 && quantity <= 10;
const itemInCatalog = (id: string) => options.value?.catalog.some((item: any) => item.item_id === id);
function rosterReason(line: DraftLine, index: number) {
  if (new Set(line.assignee_ids).size !== line.assignee_ids.length) return `${lineLabel(index)}使用人重复，请核对名单。`;
  if (line.assignee_ids.some(id => !options.value.people.some((person: any) => person.id === id)))
    return `${lineLabel(index)}有使用人不在授权名单，请重新选择。`;
  if (validQuantity(line.quantity) && line.assignee_ids.length > line.quantity) return `${lineLabel(index)}的使用人超过席位数。`;
  return '';
}
function lineCommand() : {command?: LineCommand; reason: string} {
  if (!managedForm.value || !baseline.value || !lineChanges.value) return {reason: ''};
  const before = baseline.value.lines;
  const edits: LineEdit[] = [];
  const next = lines.value;
  if (!next.length) return {reason: '仅剩一项时，请使用顶部“重置草稿”并确认。'};
  if (next.length > 5) return {reason: '最多可保留五项商品。'};
  if (next.some(line => line.line_id && !before.some(row => row.line_id === line.line_id)))
    return {reason: '本地有已不存在的商品行，请使用最新已保存稿后重新编辑。'};
  if (!next.some(line => line.line_id)) return {reason: '请保留至少一项已保存商品，或使用顶部“重置草稿”并确认。'};
  for (const old of before) {
    const index = next.findIndex(line => line.line_id === old.line_id);
    if (index < 0) { edits.push({op: 'remove', line_id: old.line_id!}); continue; }
    const line = next[index];
    const update: UpdateLine = {op: 'update', line_id: old.line_id!};
    if (line.item_id !== old.item_id) {
      if (!line.item_id || !itemInCatalog(line.item_id)) return {reason: `${lineLabel(index)}请选择授权目录商品；不要留空替换。`};
      if (next.some(other => other !== line && other.item_id === line.item_id)) return {reason: `${lineLabel(index)}商品重复，请换选或移除。`};
      update.item_id = line.item_id;
    }
    if (line.quantity !== old.quantity) {
      if (!validQuantity(line.quantity)) return {reason: `${lineLabel(index)}的席位数量须为 1 至 10 的整数。`};
      update.quantity = line.quantity;
    }
    if (!same(line.assignee_ids, old.assignee_ids)) update.assignee_ids = line.assignee_ids;
    if (update.quantity !== undefined || update.assignee_ids !== undefined || update.item_id !== undefined) {
      const reason = rosterReason(line, index);
      if (reason) return {reason};
    }
    if (line.reuse !== old.reuse) {
      if (line.reuse || hardReuse(line, index)) return {reason: '仅可取消优先复用，不能降低硬性复用要求。'};
      update.reuse = false;
    }
    if (Object.keys(update).length > 2) edits.push(update);
  }
  for (const [index, line] of next.entries()) {
    if (line.line_id) continue;
    if (!line.item_id || !itemInCatalog(line.item_id)) return {reason: `${lineLabel(index)}还未选择授权目录商品。`};
    if (before.some(other => other.item_id === line.item_id)) return {reason: `${lineLabel(index)}不能重新追加原有商品；请在原商品行修改。`};
    if (next.some(other => other !== line && other.item_id === line.item_id)) return {reason: `${lineLabel(index)}商品重复，请换选或移除。`};
    if (!validQuantity(line.quantity)) return {reason: `${lineLabel(index)}的席位数量须为 1 至 10 的整数。`};
    const reason = rosterReason(line, index);
    if (reason) return {reason};
    edits.push({op: 'add', item_id: line.item_id, quantity: line.quantity, assignee_ids: line.assignee_ids,
      ...(line.reuse ? {reuse: true} : {})});
  }
  const nextPurpose = purpose.value.trim();
  if (nextPurpose.length > 200) return {reason: '采购用途不能超过 200 字。'};
  const command = {edits, ...(nextPurpose !== baseline.value.purpose.trim() ? {purpose: nextPurpose} : {})};
  return {command, reason: ''};
}
const draftShapeReason = computed(() => {
  if (!lines.value.length || lines.value.length > 5) return '请保留 1 至 5 项采购商品。';
  for (const [index, line] of lines.value.entries()) {
    if (!line.item_id || !itemInCatalog(line.item_id)) return `${lineLabel(index)}还未选择授权目录商品。`;
    if (lines.value.findIndex(other => other.item_id === line.item_id) !== index) return `${lineLabel(index)}商品重复，请换选或移除。`;
    if (!validQuantity(line.quantity)) return `${lineLabel(index)}的席位数量须为 1 至 10 的整数。`;
    const reason = batchMode.value ? '' : rosterReason(line, index);
    if (reason) return reason;
  }
  if (!managedForm.value && incompatibleLines.value) return '当前草稿的原商品行不能变更，请在对话中明确要修改的商品。';
  return '';
});
const planReasons: Record<string, string> = {
  topup_required: '可复用席位不足，需要明确是否同意补买缺口。尚未为缺口取正式报价。',
  condition_not_met: '当前库存或金额不满足原采购条件，未生成新方案。',
  inventory_unavailable: '暂时无法核实可复用席位。',
  purpose_pending: '请先说明采购用途。',
  assignees_pending: '请先补齐使用人名单。',
  single_unassigned_unsupported: '单席空名单会按本人办理，请先明确使用人。',
  over_budget: '正式报价超过预算，请调整需求或预算后重试。',
};
function planReason(plan: any): string {
  if (!plan?.status || plan.status === 'ready') return '';
  // Error-code projections may include clarification text; prefer the local safe catalog.
  if (plan.status === 'inventory_unavailable') return planReasons.inventory_unavailable;
  if (plan.error_code) return assistantErrorMessage(plan.error_code);
  if (plan.status === 'assignees_pending') {
    const index = plan.assignment_lines?.findIndex((line: any) => line.status === 'assignees_pending') ?? -1;
    if (index >= 0 && plan.assignment_lines[index].reason) return `${lineLabel(index)}：${plan.assignment_lines[index].reason}`;
  }
  return planReasons[plan.status] ?? '当前采购计划尚未就绪，请核对需求后重试。';
}
const currentPlan = computed(() => {
  if (!prepared.value) return null;
  const budget = requirement.value?.budget_cents ?? null;
  if (prepared.value.status === 'over_budget' && budget !== null && prepared.value.budget_cents != null &&
      budget !== prepared.value.budget_cents) return null;
  const binding = preparedFor.value;
  if (binding) return binding.conversationId === props.conversation.id && same(snapshot(), binding.draft) &&
    budget === binding.budget && [binding.version, binding.displayedVersion].includes(props.conversation.version) ? prepared.value : null;
  return !dirty.value && optionsVersion.value === props.conversation.version ? prepared.value : null;
});
const displayedPlan = computed(() => currentPlan.value ?? (conflictingDraft.value ? prepared.value : null));
function preparedStatus(plan: any) {
  if (plan?.status === 'over_budget' && [plan.total_cents, plan.budget_cents, plan.excess_cents].every(Number.isFinite))
    return `新增应付 ${money(plan.total_cents)}，预算上限 ${money(plan.budget_cents)}，超过预算 ${money(plan.excess_cents)}。原需求数量已保留。`;
  return planReason(plan);
}
const blockReason = computed(() => draftBlockReason.value || (!options.value || optionsVersion.value !== props.conversation.version
  ? '请等待读取当前版本的采购草稿。' : liveSuccessor.value && revisionOf.value !== liveSuccessor.value.source_request_id
    ? '请使用当前有效的后继草稿。' : !canPrepare.value
      ? (revisionOf.value ? '原申请当前不可修订，请核对原申请。' : '原申请已提交，不能修改或重复提交。') : ''));
const eligibility = (reason: string) => ({allowed: !reason, reason});
const clarificationReason = () => askReasons[requirement.value?.ask?.type] ?? '请先处理对话中尚未明确的采购需求。';
const saveCheck = computed(() => eligibility(blockReason.value || (managedForm.value && lineChanges.value
  ? lineCommand().reason
  : draftShapeReason.value || (unresolved.value ? clarificationReason() : ''))));
const previewCheck = computed(() => {
  const blocked = blockReason.value || (exceedsReviewedCapacity.value ? '修订目标超过原单已付许可数量，请调整席数。' : '') ||
    (!props.conversation.turns.length && !revisionOf.value ? '请先保存一轮采购需求。' : '');
  if (blocked) return eligibility(blocked);
  if (draftShapeReason.value) return eligibility(draftShapeReason.value);
  if (!purpose.value.trim()) return eligibility('请确认用途：采购用途不能为空。');
  if (managedForm.value && lineChanges.value) {
    const {reason} = lineCommand();
    if (reason) return eligibility(reason);
  }
  const plan = currentPlan.value;
  const stockReason = planReason(plan);
  // No saved stock plan is required for a new draft; the versioned prepare endpoint checks it before any quote.
  if (stockReason && !['draft_required', 'draft_requirement_changed'].includes(plan.status)) return eligibility(stockReason);
  if (unresolved.value) return eligibility(clarificationReason());
  if (!batchMode.value) {
    for (const [index, line] of lines.value.entries()) {
      if (line.quantity === 1 && !line.assignee_ids.length) return eligibility(ordinary.value
        ? `${lineLabel(index)}：单席空名单会按本人办理，请先明确使用人。` : '请确认用途、商品及这一席的使用人。');
      const pending = Number(line.quantity) - line.assignee_ids.length;
      if (pending > 0 && !(ordinary.value && requirement.value.deferred_assignment))
        return eligibility(`${lineLabel(index)}还需明确 ${pending} 位使用人。`);
    }
  }
  return eligibility('');
});
const suggestionCheck = computed(() => eligibility(previewCheck.value.reason || (!hasSuggestion.value ? '当前没有可用的采购建议。' : '')));
const retryCheck = computed(() => eligibility(busy.value ? '正在核对当前操作，请稍候。'
  : !uncertainWrite.value || !options.value || successorReadOnly.value ? '没有可按原键核对的写入。' : ''));
const checkAction = (action: Action) => ({save: saveCheck, preview: previewCheck, suggestion: suggestionCheck, retry: retryCheck})[action].value;
function canRemoveLine(line: DraftLine, index: number) {
  if (batchMode.value || lines.value.length <= 1) return false;
  if (managedForm.value) return !line.line_id || lines.value.some(other => other !== line && other.line_id);
  return index >= structuredLines.value.length && !(legacySingleQuantity.value && index === 0);
}
function removeLine(index: number) {
  const line = lines.value[index];
  if (draftBlocked.value || !canPrepare.value || !line || !canRemoveLine(line, index)) return;
  lines.value.splice(index, 1);
}
function addLine() {
  if (!addReason.value) lines.value.push(emptyLine(!ordinary.value));
}
const addReason = computed(() => blockReason.value || (batchMode.value ? '批次商品由入职需求确定。'
  : lines.value.length >= 5 ? '最多可保留五项商品。'
  : !managedForm.value && legacySingleQuantity.value ? '要追加商品，请在对话中说明商品和席位数。'
  : unresolved.value && !managedForm.value ? clarificationReason() : ''));
const originalRequest = (id: string) => props.api('/v1/approval-requests/' + encodeURIComponent(id));
watch([revisionOf, () => props.conversation.id, () => props.conversation.version, () => props.refreshKey],
  async ([id, conversationId, version, refreshKey], _, onCleanup) => {
    const discarded = discardRevision === id;
    discardRevision = undefined;
    revisionEligibility.value = undefined;
    if (!id) return;
    if (discarded) {
      // A local discard never goes to the server; reuse only a check for this readback.
      const checked = checkedRevisions.get(id);
      if (checked && checked.conversationId === conversationId && checked.version === version && checked.refreshKey === refreshKey) {
        revisionEligibility.value = checked;
      }
      return;
    }
    let current = true;
    onCleanup(() => { current = false; });
    const original = await originalRequest(id).catch(() => null);
    if (current) {
      const checked = {id, conversationId, version, refreshKey, allowed: original?.can_revise === true};
      checkedRevisions.set(id, checked);
      revisionEligibility.value = checked;
    }
  }, { immediate: true });
function restore() {
  source.value = 'text';
  choiceEdited.value = selfSelected.value = false;
  savedPayment.value = undefined;
  const active = liveSuccessor.value;
  if (active || successorBoundary.value > 0) {
    if (!active || !successorAnchor.value) return;
    const turn = successorAnchor.value;
    const revision = turn.revision_draft;
    if (revision?.parent_id === active.source_request_id) {
      applySnapshot({ lines: [{ item_id: revision.item_id, quantity: revision.target_quantity, assignee_ids: [], reuse: false }],
        purpose: revision.purpose, exception: '', revisionOf: active.source_request_id });
      if (revision.payment_proof) savedPayment.value = { parent: active.source_request_id, proof: revision.payment_proof };
      return;
    }
    try {
      const draft = turn.facts?.procurement_draft ? JSON.parse(turn.facts.procurement_draft) : turn.requirement_state?.draft;
      if (draft?.revision_of !== active.source_request_id || !draft?.lines?.length) return;
      source.value = 'draft';
      applySnapshot({ lines: draft.lines, purpose: draft.purpose ?? '', exception: draft.exception_reason ?? '', revisionOf: active.source_request_id });
      if (draft.payment_proof) savedPayment.value = { parent: active.source_request_id, proof: draft.payment_proof };
    } catch {
      error.value = '草稿不可恢复，请重新核对当前范围。';
    }
    return;
  }
  if (props.revisionDraft) {
    const draft = props.revisionDraft;
    revisionOf.value = draft.parent_id;
    purpose.value = draft.purpose;
    lines.value = [{item_id: draft.item_id, quantity: draft.target_quantity, assignee_ids: [], reuse: false}];
    return;
  }
  if (props.conversation.active_since_version > 0) {
    // The server's active requirement is the only source of restored form values.
    const state = requirement.value ?? {};
    const current = state.draft;
    source.value = 'draft';
    choiceEdited.value = !!state.intent;
    purpose.value = state.purpose ?? current?.purpose ?? '';
    exception.value = current?.exception_reason ?? '';
    const rows = state.lines?.length ? state.lines : current?.lines;
    lines.value = rows?.length ? rows.map(normalizeLine) : [normalizeLine(state)];
    return;
  }
  const saved = [...props.conversation.turns]
    .reverse()
    .find((t: any) => t.facts?.procurement_draft);
  if (saved && saved === props.conversation.turns.at(-1)) {
    try {
      const draft = JSON.parse(saved.facts.procurement_draft);
      if (draft.revision_of && (!props.initialRevisionOf || props.initialRevisionOf === draft.revision_of)) {
        revisionOf.value = draft.revision_of;
        if (draft.payment_proof) savedPayment.value = {parent: draft.revision_of, proof: draft.payment_proof};
      }
    } catch {
      error.value = "草稿不可恢复，请重新核对当前范围。";
      return;
    }
  }
  if (ordinary.value) {
    const state = requirement.value;
    const current = state.draft;
    const model = props.modelSelection;
    const text = props.conversation.turns.map((turn: any) => turn.content).join(" ");
    const named = options.value.people.filter((person: any) => person.display_name &&
      text.includes(person.display_name) && options.value.people.filter((p: any) =>
        p.display_name === person.display_name).length === 1);
    const matched = options.value.catalog.filter((item: any) =>
      [item.item_id, item.name, item.name.replace(/席位$/u, "")].some(key => key && text.includes(key)));
    source.value = current ? "draft" : model ? "model" : "text";
    choiceEdited.value = !!state.intent;
    purpose.value = state.purpose ?? current?.purpose ?? model?.purpose ?? "";
    exception.value = current?.exception_reason || "";
    if (managedForm.value) {
      const authoritative = options.value.requirement_state ?? state;
      purpose.value = authoritative.purpose ?? authoritative.draft?.purpose ?? '';
      lines.value = serverRows.value.map(normalizeLine);
      return;
    }
    lines.value = state.lines?.length ? state.lines.map(normalizeLine) : current?.lines?.length ? current.lines.map(normalizeLine) : [{
      item_id: state.item_id ?? (matched.length === 1 ? matched[0].item_id : model?.item_ids?.[0]) ?? "",
      quantity: state.quantity ?? model?.quantity ?? null,
      assignee_ids: [...new Set([...(state.assignee_ids || []), ...(model?.assignee_ids || []), ...named.map((p: any) => p.id)])],
      reuse: !!state.reuse,
    }];
    if (lines.value.length === 1 && !state.lines?.length) {
      const line = lines.value[0];
      if (state.quantity_pending) line.quantity = null;
      else if (state.quantity != null) line.quantity = state.quantity;
      if (state.item_id) line.item_id = state.item_id;
      if (!props.sidepane && state.self_reference && line.quantity === 1 && !line.assignee_ids.length &&
          options.value.people.some((p: any) => p.id === options.value.self_id)) {
        line.assignee_ids = [options.value.self_id];
        selfSelected.value = true;
      }
    }
    if (sidepaneSelfNeedsChoice() && !state.draft) {
      const line = lines.value[0];
      if (lines.value.length === 1 && line.quantity === 1) {
        line.assignee_ids = line.assignee_ids.filter((id: string) => id !== options.value.self_id);
      }
    }
    return;
  }
  if (saved) {
    try {
      const draft = JSON.parse(saved.facts.procurement_draft);
      source.value = "draft";
      lines.value = draft.lines;
      purpose.value = draft.purpose;
      exception.value = draft.exception_reason || "";
      revisionOf.value = props.initialRevisionOf || draft.revision_of || "";
      const latest = props.conversation.turns.at(-1);
      if (latest && latest.version > saved.version) applyUpdate(latest.content);
    } catch {
      error.value = "草稿不可恢复，请重新核对当前范围。";
    }
  } else {
    if (props.modelSelection) {
      source.value = "model";
      purpose.value = props.modelSelection.purpose;
      lines.value = props.modelSelection.item_ids.map((id: string) => ({
        item_id: id,
        quantity: props.modelSelection.quantity,
        assignee_ids: [...props.modelSelection.assignee_ids],
        reuse: true,
      }));
      // 模型没给出商品时保留一行空白，表单里才有地方补。
      if (!lines.value.length)
        lines.value = [
          {
            item_id: "",
            quantity: props.modelSelection.quantity,
            assignee_ids: [...props.modelSelection.assignee_ids],
            reuse: true,
          },
        ];
      return;
    }
    const text = props.conversation.turns.map((t: any) => t.content).join(" ");
    purpose.value = text;
    const quantity = text.match(/([1-9][0-9]?)\s*(?:位|名|个|席|套|份)/);
    lines.value[0].quantity = quantity
      ? Number(quantity[1])
      : /两位|两名|两席/.test(text)
        ? 2
        : 1;
    const matches = options.value.catalog.filter(
      (i: any) =>
        text.includes(i.name) ||
        text.includes(i.item_id) ||
        (/设计/.test(text) && /design/i.test(i.item_id)),
    );
    if (matches.length === 1) lines.value[0].item_id = matches[0].item_id;
    for (const line of lines.value) {
      const named = options.value.people.filter(
        (p: any) => p.display_name && text.includes(p.display_name),
      );
      // Homonyms remain explicit choices, never resolve by order.
      if (
        named.length === line.quantity &&
        named.every(
          (p: any) =>
            named.filter((n: any) => n.display_name === p.display_name)
              .length === 1,
        )
      )
        line.assignee_ids = named.map((p: any) => p.id);
    }
  }
}
function applyUpdate(text: string) {
  const ordinal = text.match(/第([一二三四五1-5])项/);
  const ordinals: Record<string, number> = {
    一: 0,
    二: 1,
    三: 2,
    四: 3,
    五: 4,
  };
  const index = ordinal
    ? (ordinals[ordinal[1]] ?? Number(ordinal[1]) - 1)
    : lines.value.length === 1
      ? 0
      : -1;
  if (index < 0 || !lines.value[index]) {
    error.value = "请明确修改哪项商品，并核对选择卡。";
    return;
  }
  const line = lines.value[index];
  const quantity = text.match(
    /(?:数量|改为|改成|调整为)\s*([1-9][0-9]?|[一两二三四五六七八九十])(?:位|名|个|席|套|份)?/,
  );
  const numerals: Record<string, number> = {
    一: 1,
    两: 2,
    二: 2,
    三: 3,
    四: 4,
    五: 5,
    六: 6,
    七: 7,
    八: 8,
    九: 9,
    十: 10,
  };
  if (quantity) line.quantity = numerals[quantity[1]] ?? Number(quantity[1]);
  const matches = options.value.catalog.filter(
    (i: any) => text.includes(i.item_id) || text.includes(i.name),
  );
  if (matches.length === 1) line.item_id = matches[0].item_id;
  const named = options.value.people.filter(
    (p: any) => p.display_name && text.includes(p.display_name),
  );
  if (
    named.length &&
    named.every(
      (p: any) =>
        named.filter((n: any) => n.display_name === p.display_name).length ===
        1,
    )
  )
    line.assignee_ids = named.map((p: any) => p.id);
  const changedPurpose = text.match(/用途(?:改为|改成|是)\s*(.+)/);
  if (changedPurpose) purpose.value = changedPurpose[1].slice(0, 500);
}
function readStamp() {
  return { sid: props.conversation.id, version: props.conversation.version, generation: loadGeneration };
}
function sameReadScope(stamp: ReturnType<typeof readStamp>) {
  return alive && stamp.sid === props.conversation.id && stamp.generation === loadGeneration;
}
function currentRead(stamp: ReturnType<typeof readStamp>) {
  return sameReadScope(stamp) && stamp.version === props.conversation.version;
}
async function load() {
  ++loadGeneration;
  const stamp = readStamp();
  optionsVersion.value = undefined;
  if (successorReadOnly.value || props.seatAftercareIntent) {
    options.value = null;
    return;
  }
  const value = await props.api(root + stamp.sid + "/procurement-options");
  if (!currentRead(stamp)) return;
  // Older clients/fixtures lack the branch contract; a versioned server must match exactly.
  if (value.version !== stamp.version &&
      (value.version !== undefined || props.conversation.active_since_version !== undefined)) {
    options.value = null;
    error.value = "采购选项不属于当前版本，请重新读取会话。";
    return;
  }
  error.value = "";
  const previous = baseline.value;
  const local = snapshot();
  const localChoices = choices();
  const editedChoices = !same(localChoices, baselineChoices.value);
  const open = formOpen.value;
  options.value = value;
  optionsVersion.value = stamp.version;
  const initialRevision = liveSuccessor.value || successorBoundary.value > 0 ||
    (props.conversation.active_since_version > 0 && !props.conversation.submissions.length)
    ? '' : props.initialRevisionOf ?? '';
  applySnapshot({lines: [emptyLine()], purpose: '', exception: '', revisionOf: initialRevision});
  restore();
  if (!ordinary.value && source.value === 'model' && sidepaneSelfNeedsChoice() &&
      lines.value.length === 1 && lines.value[0].quantity === 1) {
    lines.value[0].assignee_ids = lines.value[0].assignee_ids.filter((id: string) => id !== value.self_id);
  }
  if (!(props.conversation.active_since_version > 0) && !props.sidepane && !ordinary.value &&
      props.explanation?.self_reference && lines.value.length === 1 &&
      lines.value[0].quantity === 1 && !lines.value[0].assignee_ids.length &&
      value.people.some((p: any) => p.id === value.self_id)) {
    lines.value[0].assignee_ids = [value.self_id];
    selfSelected.value = true;
    choiceEdited.value = true;
  }
  if (value.onboarding_batch?.demand?.session_id === props.conversation.id) {
    lines.value = value.onboarding_batch.item_ids.map((id: string) => ({
      item_id: id,
      quantity: value.onboarding_batch.members.length,
      assignee_ids: [],
      reuse: false,
    }));
  }
  if (initialRevision) revisionOf.value = initialRevision;
  const remote = snapshot();
  baselineChoices.value = choices();
  const binding = preparedFor.value;
  const samePreparedDraft = binding && binding.conversationId === stamp.sid && binding.version === stamp.version &&
    same(remote, binding.draft) && (requirement.value?.budget_cents ?? null) === binding.budget;
  if (!samePreparedDraft && (value.stock_plan || binding || prepared.value?.status === 'over_budget' || (previous && !same(remote, previous)))) {
    setStockPlan(value.stock_plan);
  }
  if (previous && !same(remote, previous)) savedNotice.value = '';
  if (previous) {
    reconcileDraft(previous, remote, local);
    if (editedChoices && !same(remote, snapshot())) {
      choiceEdited.value ||= localChoices.choiceEdited;
      if (!localChoices.selfSelected && !same(local.lines, previous.lines)) selfSelected.value = false;
    }
  }
  if (!conflictingDraft.value) baseline.value = remote;
  formOpen.value =
    open || !!conflictingDraft.value ||
    !!revisionOf.value ||
    !!props.runFailed ||
    (ordinary.value && !complete.value) ||
    (hasSuggestion.value && !complete.value && !localAsk.value?.options.length);
}
function allocation(line: any) {
  if (options.value?.onboarding_batch)
    return { purchase: line.quantity, reuse: [] };
  let remaining = [...line.assignee_ids];
  const reuse: any[] = [];
  if (line.reuse)
    for (const license of options.value.licenses.filter(
      (l: any) => l.item_id === line.item_id,
    )) {
      const people = remaining.splice(0, license.available);
      if (people.length)
        reuse.push({ order_id: license.order_id, assignee_ids: people });
    }
  return {
    reuse,
    purchase:
      line.quantity - reuse.reduce((s, a) => s + a.assignee_ids.length, 0),
  };
}
async function prepare(action: Action = 'preview') {
  if (!checkAction(action).allowed) return;
  const retry = action === 'retry';
  const saveOnly = retry ? attempt.saveOnly : action === 'save';
  const command = retry ? attempt.command : lineCommand().command;
  const stamp = readStamp();
  const targetConversationId = stamp.sid;
  const ownSavedVersions = new Set<number>();
  const stillCurrent = () => sameReadScope(stamp) &&
    (props.conversation.version === stamp.version || ownSavedVersions.has(props.conversation.version));
  let step: "turn" | "quote" | "proposal" | undefined;
  let materializingLineEdit = false;
  const execute = async () => {
    if (!stillCurrent()) return;
    error.value = "";
    try {
      let original: any;
      if (revisionOf.value && !uncertainWrite.value) {
        if (!canRevise.value) return;
        const id = revisionOf.value, version = props.conversation.version, refreshKey = props.refreshKey;
        original = await originalRequest(id);
        if (!stillCurrent() || revisionOf.value !== id || conflictingDraft.value) return;
        if (original?.can_revise !== true) {
          const checked = {id, conversationId: targetConversationId, version, refreshKey, allowed: false};
          checkedRevisions.set(id, checked);
          revisionEligibility.value = checked;
          error.value = "原申请当前不具备修订资格，请返回原流程核对。";
          return;
        }
      }
      const signature = JSON.stringify([
        snapshot(), saveOnly, command,
      ]);
      if (
        !attempt || (!uncertainWrite.value && (
          attempt.signature !== signature ||
          (!attempt.body && attempt.savedVersion < props.conversation.version)
        ))
      )
        attempt = {
          signature,
          turn_key: crypto.randomUUID(),
          proposal_key: crypto.randomUUID(),
          version: props.conversation.version,
          saveOnly,
          command,
        };
      if (!attempt.body) {
        const draft = {
          lines: lines.value.map(({item_id, quantity, assignee_ids, reuse}) => ({item_id, quantity, assignee_ids, reuse})),
          purpose: purpose.value,
          exception_reason: exception.value,
          revision_of: revisionOf.value,
          payment_proof: liveSuccessor.value
            ? (savedPayment.value?.parent === revisionOf.value ? savedPayment.value.proof : undefined)
            : (props.revisionDraft?.parent_id === revisionOf.value ? props.revisionDraft.payment_proof
              : savedPayment.value?.parent === revisionOf.value ? savedPayment.value.proof : undefined),
        };
        let savedVersion = attempt.savedVersion as number | undefined;
        while (savedVersion === undefined) {
          const activeCommand: LineCommand | undefined = attempt.command;
          const expectedVersion: number = attempt.version;
          step = "turn";
          if (!attempt.turnInit) sentDraft.value = snapshot();
          attempt.turnInit ??= post({
            turn_key: attempt.turn_key,
            expected_version: expectedVersion,
            content: activeCommand ? '更新采购草稿' : ordinary.value ? '保存采购草稿' : '已明确采购使用人、商品与数量，准备新方案',
            ...(activeCommand ? {procurement_line_edit: activeCommand} : {facts: { procurement_draft: JSON.stringify(draft) }}),
          });
          const saved = await props.api(root + targetConversationId + "/turns", attempt.turnInit);
          if (!stillCurrent()) return;
          const submittedDraft = sentDraft.value;
          uncertainWrite.value = false;
          sentDraft.value = undefined;
          savedVersion = saved.version;
          if (typeof savedVersion === 'number') ownSavedVersions.add(savedVersion);
          attempt.savedVersion = savedVersion;
          if (activeCommand || (retry && stamp.version !== expectedVersion)) {
            setStockPlan();
            emit('invalidate-proposal');
            const state = saved.requirement_state;
            let official: DraftSnapshot | undefined;
            if (typeof savedVersion === 'number' && savedVersion >= stamp.version) {
              optionsVersion.value = undefined;
              if (activeCommand && state && !conflictingDraft.value) {
                const rows = numberedRows(state).map(normalizeLine);
                if (rows.length && rows.every(row => row.line_id)) {
                  official = {lines: rows, purpose: state.purpose ?? '',
                    exception: state.draft?.exception_reason ?? '', revisionOf: ''};
                  applySnapshot({...official, exception: submittedDraft?.exception ?? exception.value});
                  baseline.value = official;
                  baselineChoices.value = choices();
                }
              }
              emit('version-synced', {conversationId: targetConversationId, version: savedVersion, revision: saved.current_revision ?? null});
            }
            const canMaterialize = !saveOnly && !retry && official && savedVersion === expectedVersion + 1 &&
              !saved.replayed && !state.ask && !draftShapeReason.value && !!purpose.value.trim();
            if (!canMaterialize) {
              attempt = null;
              savedNotice.value = activeCommand ? '已保存行编辑。本轮未取正式报价。' : '已核对原写入，请按最新草稿继续。';
              emit('changed');
              return;
            }
            // Line edits invalidate the saved quote draft; materialize only the authoritative returned rows.
            materializingLineEdit = true;
            draft.lines = lines.value.map(({item_id, quantity, assignee_ids, reuse}) => ({item_id, quantity, assignee_ids, reuse}));
            draft.purpose = purpose.value;
            draft.exception_reason = exception.value;
            optionsVersion.value = savedVersion;
            attempt = {signature: JSON.stringify([snapshot(), false, undefined]), version: savedVersion,
              turn_key: crypto.randomUUID(), proposal_key: attempt.proposal_key, saveOnly: false};
            savedVersion = undefined;
            continue;
          }
          // The legacy facts turn is acknowledged, so it can reuse the same authorized catalog and form.
          if (optionsVersion.value === expectedVersion && typeof savedVersion === 'number') optionsVersion.value = savedVersion;
          baseline.value = snapshot();
          baselineChoices.value = choices();
          if (typeof savedVersion === "number") {
            emit("version-synced", {
              conversationId: targetConversationId,
              version: savedVersion,
              revision: saved.current_revision ?? null,
            });
          } else {
            emit('changed');
            return;
          }
        }
        step = "quote";
        if (ordinary.value) {
          if (saveOnly) {
            savedNotice.value = seatsPending.value
              ? `草稿已保存，还有 ${seatsPending.value} 席待指定。` : "草稿已保存。";
            source.value = "draft";
            baselineChoices.value = choices();
            if (!requirement.value.deferred_assignment && (requirement.value.reuse || lines.value.some(line => line.reuse))) {
              const result = await props.api(
                root + targetConversationId + "/procurement-prepare",
                post({ expected_version: savedVersion, quote: false }),
              );
              if (!stillCurrent()) return;
              setPreparedResult(result, savedVersion);
            }
            emit("changed");
            return;
          }
          const result = await props.api(
            root + targetConversationId + "/procurement-prepare", post({ expected_version: savedVersion }),
          );
          if (!stillCurrent()) return;
          setPreparedResult(result, savedVersion);
          if (result.status !== 'ready') {
            formOpen.value = true;
            if (materializingLineEdit) emit('changed');
            return;
          }
          attempt.body = { proposal_key: attempt.proposal_key, expected_version: savedVersion, request: result.request };
        } else {
        const prepared: any[] = [];
        let total = 0;
        let correctionId: string | undefined;
        if (revisionOf.value && !original) original = await originalRequest(revisionOf.value);
        if (!stillCurrent()) return;
        if (revisionOf.value && original?.can_revise !== true) {
          error.value = "原申请当前不具备修订资格，请返回原流程核对。";
          return;
        }
        const paymentProof = draft.payment_proof ?? (successorBoundary.value > 0 ? undefined : original?.revision_scope?.payment_proof);
        for (const line of lines.value) {
          let originalOrder: string | undefined;
          if (revisionOf.value) {
            const context = original.snapshot.procurement;
            correctionId = liveSuccessor.value ? liveSuccessor.value.correction_id ?? undefined :
              (original.corrections?.find(
                (c: any) => c.source_id === revisionOf.value && !c.result_id,
              )?.id ||
              (revisionOf.value === props.initialRevisionOf ? props.initialCorrectionId : undefined));
            const retained = original.procurement_result?.retained_orders || [];
            originalOrder = (original.execution?.steps || []).find(
              (s: any) =>
                s.operation === "money.create_order" &&
                s.status === "succeeded" &&
                original.snapshot.plan.steps.find((p: any) => p.id === s.step_id)
                  ?.arguments.item === line.item_id,
            )?.result?.id;
            if (!originalOrder)
              originalOrder = retained.find(
                (o: any) => o.item_id === line.item_id,
              )?.order_id;
            if (!context) throw new Error("原申请不是采购申请");
          }
          const a = allocation(line);
          if (originalOrder) {
            prepared.push({
              item_id: line.item_id,
              quantity: line.quantity,
              assignee_ids: line.assignee_ids,
              reuse_order_id: originalOrder,
            });
            continue;
          }
          const q = a.purchase
            ? await props.api(
                "/v1/procurement/quote",
                post({ item_id: line.item_id, quantity: a.purchase }),
              )
            : null;
          if (!stillCurrent()) return;
          total += q?.total_cents || 0;
          prepared.push({
            item_id: line.item_id,
            quantity: line.quantity,
            assignee_ids: line.assignee_ids,
            ...(q ? { quote: q.quote } : {}),
            ...(a.reuse.length ? { reuse_allocations: a.reuse } : {}),
          });
        }
        attempt.body = {
          proposal_key: attempt.proposal_key,
          expected_version: savedVersion,
          ...(correctionId ? { correction_id: correctionId } : {}),
          request: {
            business_type: "procurement",
            text: "采购助手明确方案",
            purpose: purpose.value,
            department_id: options.value.department_id,
            lines: prepared,
            expected_total_cents: total,
            ...(options.value.onboarding_batch
              ? {
                  onboarding_person_ids:
                    options.value.onboarding_batch.members.map(
                      (m: any) => m.person_id,
                    ),
                }
              : {}),
            ...(exception.value ? { exception_reason: exception.value } : {}),
            ...(revisionOf.value ? { revision_of: revisionOf.value } : {}),
            ...(paymentProof ? { payment_proof: paymentProof } : {}),
          },
        };
        }
      }
      step = "proposal";
      attempt.proposalInit ??= post(attempt.body);
      await props.api(root + targetConversationId + "/proposals", attempt.proposalInit);
      if (stillCurrent()) {
        uncertainWrite.value = false;
        attempt = null;
        emit("changed");
      }
    } catch (e) {
      if (stillCurrent()) {
        const failure = e && typeof e === 'object' ? e as {status?: number; code?: string} : undefined;
        const status = failure?.status, code = failure?.code;
        const context: AssistantErrorContext = {
          scope: step === 'turn' ? 'conversation' : step ? 'proposal' : 'standalone',
          expectedVersion: step === 'turn' ? attempt?.version : step ? attempt?.savedVersion : undefined,
        };
        const result = classifyAssistantError(e, context);
        const validation = status === 422 && (!code || code === 'validation_error');
        const isWrite = step === 'turn' || step === 'proposal';
        uncertainWrite.value = isWrite && result.kind === 'uncertain' && !validation;
        const renewQuote = (step === 'quote' || step === 'proposal') && attempt?.savedVersion !== undefined &&
          ['procurement_quote_changed_or_expired', 'procurement_lead_exception_explanation_required',
            'procurement_seat_capacity_insufficient'].includes(code ?? '') &&
          (result.kind === 'stale' || result.kind === 'business');
        if (!uncertainWrite.value) {
          if (renewQuote) {
            attempt.body = undefined;
            attempt.proposalInit = undefined;
            attempt.proposal_key = crypto.randomUUID();
          } else {
            attempt = null;
          }
          sentDraft.value = undefined;
        }
        error.value = uncertainWrite.value ? `${result.message} 原写入结果待核对。`
          : validation || result.kind === 'version-conflict' ? `写前拒绝：${validation ? assistantErrorMessage(undefined, 422) : result.message}`
          : result.message;
        if (result.kind === 'version-conflict') {
          emit('conflict', e, context);
        } else if (result.kind === 'stale') {
          setStockPlan();
          emit('invalidate-proposal');
          if (revisionOf.value && code === 'procurement_revision_target_exceeds_paid_license') {
            rejectedTarget.value = targetKey.value;
            error.value = '修订未提交：目标超过原单已付许可数量。请调整目标席数后重新核对。';
          } else if (revisionOf.value && code === 'procurement_payment_changed') {
            error.value = '修订未提交：原单付款状态已变化。已保留目标，请重新核对原单并取得新方案。';
          }
          emit('open-draft');
        } else if (code === 'procurement_lead_exception_explanation_required') {
          error.value = '本部门已有同款采购。请在右侧“例外业务说明”填写重复采购的原因，再重新取得报价。';
          emit('open-draft');
        }
        formOpen.value = true;
        if (result.kind === 'private-view') {
          options.value = null;
          setStockPlan();
          lines.value = [];
          purpose.value = exception.value = '';
          baseline.value = conflictingDraft.value = undefined;
          emit('invalidate-proposal');
          emit('changed');
        }
      }
    }
  };
  if (props.runWrite) {
    await props.runWrite(execute);
  } else {
    localBusy.value = true;
    try {
      await execute();
    } finally {
      if (alive) localBusy.value = false;
    }
  }
}
watch(
  () => !!options.value && (!!formOpen.value || batchMode.value || choiceEdited.value ||
    (ordinary.value && !unresolved.value && !!lines.value[0]?.item_id) ||
    (hasSuggestion.value && !!lines.value[0]?.item_id)),
  (available) => { if (props.sidepane) emit("draft-available", available); },
  { immediate: true },
);

let loadGeneration = 0;
watch([() => props.conversation.id, () => props.conversation.active_since_version ?? 0], () => {
  ++loadGeneration;
  options.value = null;
  optionsVersion.value = undefined;
  baseline.value = undefined;
  conflictingDraft.value = undefined;
  sentDraft.value = undefined;
  attempt = null;
  uncertainWrite.value = false;
  localBusy.value = false;
  checkedRevisions.clear();
  revisionEligibility.value = undefined;
  discardRevision = undefined;
  revisionOf.value = '';
  resolvedAppendAsk.value = undefined;
  setStockPlan();
  rejectedTarget.value = '';
  savedNotice.value = '';
  error.value = '';
  formOpen.value = false;
}, { flush: 'sync' });
watch(
  [() => props.conversation.id, () => props.conversation.active_since_version ?? 0, () => props.refreshKey ?? props.conversation.version, () => props.resumeSeq],
  () => {
    const pending = load();
    const stamp = readStamp();
    void pending.catch((e) => {
      if (!currentRead(stamp)) return;
      const result = classifyAssistantError(e, {scope: 'standalone'});
      error.value = result.message;
      if (result.kind === 'private-view') {
        options.value = null;
        setStockPlan();
        lines.value = [];
        purpose.value = exception.value = '';
        baseline.value = conflictingDraft.value = sentDraft.value = undefined;
        attempt = null;
        uncertainWrite.value = false;
        emit('invalidate-proposal');
      }
    });
  },
  {immediate: true},
);
onBeforeUnmount(() => {
  alive = false;
  options.value = null;
  attempt = null;
  lines.value = [];
});
</script>
<template>
  <SeatRefundForm
    v-if="seatAftercareIntent === 'seat_refund'"
    :api="api"
    :session-id="conversation.id"
    :disabled="busy"
    :sidepane="sidepane"
    :draft-target="draftTarget"
    @preview-ready="emit('open-draft')"
    @open-detail="emit('open-draft')"
  />
  <SeatRebindForm v-else-if="seatAftercareIntent === 'seat_rebind'" :api="api" :session-id="conversation.id" intent="seat_rebind" :disabled="busy" />
  <section v-else :aria-label="sidepane ? '采购办理建议' : '采购方案编辑'">
    <p v-if="error" role="alert">{{ error }}</p>
    <button v-if="uncertainWrite && options" :disabled="!retryCheck.allowed" @click="prepare('retry')">按原键重试</button>
    <p v-else-if="blockedTarget === targetKey && blockedReason" role="alert">{{ blockedReason }}</p>
    <template v-if="options">
      <p v-if="options.onboarding_batch">
        整单聚合入职需求：{{
          options.onboarding_batch.members
            .map((m: any) => m.person_id)
            .join("、")
        }}；未绑定席位将等待逐人入职交付，不表示已完成入职。
      </p>
      <p v-if="generated" class="suggest-note">
        办理单已生成，请在办理单里核对并确认。需要调整时{{ sidepane ? '打开右侧草稿' : '展开下面的表单' }}重新生成。
      </p>
      <p v-if="savedNotice" role="status">{{ savedNotice }}</p>
      <p v-if="ordinary && requirement.quantity_pending" class="suggest-note">席位数量待明确，原数量不能用于生成方案。</p>
      <p v-if="ordinary && requirement.budget_cents != null" class="suggest-note">本次新增支付上限：{{ money(requirement.budget_cents) }}</p>
      <p v-if="ordinary && requirement.deferred_assignment" class="suggest-note">先买后分配：{{ seatsPending ? `已指定 ${lines.reduce((sum, line) => sum + new Set(line.assignee_ids).size, 0)} 位，暂不指定 ${seatsPending} 席。` : '已全部指定使用人。' }}</p>
      <template v-if="ordinary && displayedPlan">
        <template v-if="displayedPlan.previous">
          <p v-for="line in displayedPlan.previous.lines" :key="line.item_id">上次方案：{{ itemName(line.item_id) }}，复用 {{ line.reuse }} 席，新购 {{ line.purchase }} 席。</p>
          <p>上次应付 {{ money(displayedPlan.previous.total_cents) }}<span v-if="displayedPlan.total_cents != null">；本次应付 {{ money(displayedPlan.total_cents) }}</span>。</p>
        </template>
        <p v-for="line in displayedPlan.lines" :key="line.item_id">{{ itemName(line.item_id) }}：需求 {{ line.quantity }} 席，拟复用 {{ line.reuse }} 席，缺口 {{ line.purchase }} 席。</p>
        <p v-if="preparedStatus(displayedPlan)" :role="sidepane && draftTarget ? undefined : 'status'">{{ preparedStatus(displayedPlan) }}</p>
        <p v-for="(row, index) in displayedPlan.assignment_lines ?? []" :key="row.line_id ?? row.item_id">
          {{ lineLabel(Number(index)) }} {{ itemName(row.item_id) }}：已指定 {{ row.assigned }}/{{ row.quantity }} 席，{{ row.pending ? `待指定 ${row.pending} 席` : '已全部指定' }}。{{ row.status !== 'ready' ? row.reason : '' }}
        </p>
      </template>
      <div v-if="savedAppendOptions.length" class="suggest" data-ask-type="item">
        <p class="ask">{{ appendQuestion }}</p>
        <div class="choices">
          <button v-for="item in savedAppendOptions" :key="item.item_id" type="button" :disabled="draftBlocked" @click="chooseSavedAppend(item.item_id)">{{ item.name }}</button>
        </div>
      </div>
      <button v-if="sidepane && !draftTarget && canDiscard && !conflictingDraft" type="button" @click="discardLocalDraft">放弃未保存修改</button>
      <template v-if="!generated && (hasSuggestion || localAsk)">
        <div v-if="localAsk" class="suggest" :data-ask-type="localAsk.type">
          <p class="ask">{{ localAsk.question }}</p>
          <div class="choices">
            <button v-for="option in localAsk.options" :key="option.value" type="button" :disabled="draftBlocked || (appendItemChoice && lines.some(line => line.item_id === option.value))" @click="chooseLocal(option.value)">{{ option.label }}</button>
          </div>
        </div>
        <p v-if="selfNotice" class="suggest-note">使用人按"为我"认定为 {{ nameOf(options.self_id) }}，可以改</p>
        <p data-testid="procurement-sentence">
          <b>{{ sourceLabels[source] }}：</b>{{ sentence }}。
        </p>
      </template>
      <div v-if="hasSuggestion && (ordinary || complete)" class="suggest">
        <p class="suggest-note">
          点击后取得供应方报价并生成办理单；你确认前不下单、不扣款。
        </p>
        <p
          v-if="revisionOf && revisionOf === initialRevisionOf && retainedCount != null"
          class="suggest-note"
        >
          保留已办成的 {{ retainedCount }} 项，本次只办剩余部分
        </p>
        <button
          type="button"
          class="step-cta"
          :disabled="!suggestionCheck.allowed"
          @click="prepare('suggestion')"
        >
          按此建议生成办理单
        </button>
        <p v-if="!suggestionCheck.allowed" class="suggest-note">{{ suggestionCheck.reason }}</p>
      </div>
      <p v-else-if="hasSuggestion && !localAsk && missing.length" class="suggest-note need">
        {{ sourceLabels[source] }}还差{{ missing.join("、") }}，请在{{ sidepane ? '右侧草稿' : '下面的表单' }}里补齐。
      </p>
      <p
        v-else-if="
          !generated && !localAsk && modelAvailable !== false && !conversation.submissions.length && !runFailed
        "
        class="suggest-note"
      >
        发送需求并查证后，这里会给出采购建议。
      </p>
      <p v-if="runFailed" class="suggest-note">
        这一轮没有得到可用建议。可以换个说法再发一次，或者直接用{{ sidepane ? '右侧草稿' : '下面的表单' }}填写。
      </p>
      <Teleport v-if="!sidepane || draftTarget" :to="draftTarget || undefined" :disabled="!sidepane">
      <component
        :is="sidepane ? 'section' : 'details'"
        :class="sidepane ? 'draft-fields' : 'form-fallback'"
        :aria-label="sidepane ? '采购方案编辑' : undefined"
        :open="sidepane ? undefined : formOpen"
        @toggle="formOpen = ($event.target as HTMLDetailsElement).open"
      >
        <summary v-if="!sidepane">
          {{
            generated
              ? "修改并重新生成"
              : complete || localAsk
                ? "修改建议"
                : "改用表单填写"
          }}
        </summary>
        <p class="suggest-note">
          人员、目录和许可来自当前授权查询。生成办理单前只产生报价记录。
        </p>
        <div v-if="conflictingDraft" class="suggest" role="group" aria-label="采购草稿冲突">
          <p role="alert">本地编辑与最新会话有冲突。请核对后选择保留编辑或使用最新已保存稿。</p>
          <button type="button" :disabled="!canDiscard" @click="keepLocalDraft">保留我的编辑</button>
          <button v-if="canDiscard" type="button" @click="discardLocalDraft">使用最新已保存稿</button>
        </div>
        <button v-else-if="canDiscard" type="button" @click="discardLocalDraft">放弃未保存修改</button>
        <p v-if="error && sidepane" role="alert">{{ error }}</p>
        <label>采购用途<input v-model="purpose" :maxlength="managedForm ? 200 : 500" :disabled="draftBlocked || !canPrepare && !revisionOf" /></label>
        <fieldset v-for="(line, index) in lines" :key="line.line_id ?? index" :disabled="draftBlocked || !canPrepare && !revisionOf">
          <legend>商品 {{ index + 1 }}<template v-if="managedForm && line.line_id"> · {{ line.line_id }}</template></legend>
          <label
            >选择商品<select
              v-model="line.item_id"
              aria-label="选择商品"
              :disabled="batchMode || (!managedForm && (!!structuredLines[index]?.item_id || (ordinary && !structuredLines.length && index === 0 && !!requirement.item_id)))"
            >
              <option value="">请选择可信目录商品</option>
              <option
                v-for="item in options.catalog"
                :key="item.item_id"
                :value="item.item_id"
                :disabled="lines.some((other, otherIndex) => otherIndex !== index && other.item_id === item.item_id) || (managedForm && !line.line_id && serverRows.some(row => row.item_id === item.item_id))"
              >
                {{ item.name }} · {{ item.vendor }}
              </option>
            </select></label
          >
          <label
            >席位数量<input
              v-model.number="line.quantity"
              type="number"
              min="1"
              max="10"
              :disabled="batchMode || (!managedForm && ordinary && (unresolved || (!requirement.lines?.length && index === 0 && requirement.quantity != null)))"
          /></label>
          <label
            >确认使用人<select
              v-model="line.assignee_ids"
              multiple
              aria-label="确认使用人"
              :disabled="!!options.onboarding_batch"
            >
              <option
                v-for="person in options.people"
                :key="person.id"
                :value="person.id"
              >
                {{ person.display_name || "姓名未提供" }} ·
                {{ person.department_id }} · {{ person.id }}
              </option>
            </select></label
          >
          <label
            ><input
              v-model="line.reuse"
              type="checkbox"
              :disabled="batchMode || hardReuse(line, index) || (managedForm ? !serverRows.some(row => row.line_id === line.line_id && reuseMode(row) !== 'none') : (ordinary && !structuredLines.length && index === 0 && !!requirement.reuse))"
            />优先使用当前合法空闲许可</label
          >
          <p
            v-for="license in (ordinary ? [] : options.licenses).filter(
              (l: any) => l.item_id === line.item_id,
            )"
            :key="license.order_id"
          >
            来源 {{ license.order_id }} · 可用 {{ license.available }} 席 · 至
            {{ license.valid_until }}
          </p>
          <p v-if="line.item_id && line.quantity != null && !ordinary">
            拟复用 {{ line.quantity - allocation(line).purchase }} 席；待报价新购
            {{ allocation(line).purchase }} 席。费用以随后供应方报价为准。
          </p>
          <p v-if="hardReuse(line, index)" class="suggest-note">此行有硬性复用要求，不能取消。</p>
          <p v-if="managedForm && line.line_id && !canRemoveLine(line, index)" class="suggest-note">仅剩一项已保存商品；如需移除，请使用顶部“重置草稿”并确认。</p>
          <button v-if="canRemoveLine(line, index)" type="button" @click="removeLine(index)">
            移除此商品
          </button>
        </fieldset>
        <button
          type="button"
          :disabled="!!addReason"
          @click="addLine"
        >
          增加方案商品
        </button>
        <p v-if="addReason" class="suggest-note">{{ addReason }}</p>
        <label
          >例外业务说明（原制度要求时填写）<input
            v-model="exception"
            :disabled="draftBlocked"
        /></label>
        <label v-if="conversation.submissions.length || options.requests.length"
          >原申请后继<select v-model="revisionOf" aria-label="原申请后继" :disabled="draftBlocked">
            <option value="">新办事项（已有提交时须选后继）</option>
            <option v-for="s in options.requests" :key="s.id" :value="s.id">
              {{ s.id }} · {{ s.status }}
            </option>
          </select></label
        >
        <p
          v-if="revisionOf && revisionOf === initialRevisionOf && retainedCount != null"
          class="suggest-note"
        >
          保留已办成的 {{ retainedCount }} 项，本次只办剩余部分
        </p>
        <button v-if="ordinary" type="button" :disabled="!saveCheck.allowed" @click="prepare('save')">
          保存采购草稿
        </button>
        <p v-if="ordinary && !saveCheck.allowed" class="suggest-note">{{ saveCheck.reason }}</p>
        <p v-if="(revisionOf || conversation.submissions.length) && !canRevise" class="suggest-note">
          请进入原申请详情核对可办理操作。
          <a v-if="revisionOf" :href="`#/workspace/requests/${encodeURIComponent(revisionOf)}`">核对原申请</a>
        </p>
        <button v-if="canPrepare || ordinary" type="button" class="step-cta" :disabled="!previewCheck.allowed" @click="prepare('preview')">
          取得报价并预演新方案
        </button>
        <p v-if="!previewCheck.allowed" class="suggest-note" :role="sidepane && preparedStatus(currentPlan) ? 'status' : !ordinary && !busy ? 'alert' : undefined">
          {{ sidepane && preparedStatus(currentPlan) && previewCheck.reason === planReason(currentPlan)
            ? preparedStatus(currentPlan) : previewCheck.reason }}
        </p>
      </component>
      </Teleport>
    </template>
  </section>
</template>
<style scoped>
input:not([type="checkbox"]),
select {
  width: 100%;
  box-sizing: border-box;
}
fieldset {
  margin-block: 16px;
  padding: 16px;
  border: 1px solid var(--border, #ccd4df);
}
label {
  display: block;
  margin-block: 12px;
}
select[multiple] {
  min-height: 100px;
}
</style>
