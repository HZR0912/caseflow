<script setup lang="ts">
import { computed, ref, onMounted, onBeforeUnmount, watch } from "vue";
import { ApiError } from "./session";
import { money } from "./money";
const props = defineProps<{
  api: (path: string, init?: RequestInit) => Promise<any>;
  conversation: any;
  modelSelection?: any;
  explanation?: any;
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
  busy?: boolean;
  runWrite?: (action: () => Promise<void>) => Promise<void>;
  sidepane?: boolean;
  draftTarget?: HTMLElement | null;
}>();
const emit = defineEmits<{
  changed: [];
  "draft-available": [available: boolean];
  conflict: [blocked?: {target: string; reason: string}];
  "version-synced": [
    payload: { conversationId: string; version: number; revision?: number | null },
  ];
}>();
const options = ref<any>(null),
  error = ref(""),
  localBusy = ref(false);
const busy = computed(() => Boolean(props.busy) || localBusy.value);
const purpose = ref(""),
  exception = ref(""),
  revisionOf = ref("");
const lines = ref<any[]>([
  { item_id: "", quantity: 1, assignee_ids: [], reuse: true },
]);
// 建议从哪里来：模型查证或已保存的草稿。按对话文字的关键词匹配只用来预填表单，
// 不当作建议展示：它没有经过查证，用途也只是整句原话。
const source = ref<"model" | "draft" | "text">("text");
const choiceEdited = ref(false);
const selfSelected = ref(false);
// 表单是兜底：建议完整或只差一次点选时收起；建议缺项且无法点选时自动展开。
const formOpen = ref(false);
const rejectedTarget = ref("");
const savedPayment = ref<{parent: string; proof: string}>();
const targetKey = computed(() => JSON.stringify([revisionOf.value, lines.value.map(l => [l.item_id, l.quantity])]));
const exceedsReviewedCapacity = computed(() => rejectedTarget.value === targetKey.value || props.blockedTarget === targetKey.value);
watch(
  [() => props.initialRevisionOf, () => props.resumeSeq],
  ([rev]) => {
    if (rev) {
      revisionOf.value = rev;
      formOpen.value = true;
    }
  },
  { immediate: true },
);
const sourceLabels = {
  model: "模型建议",
  draft: "已保存的草稿",
  text: "待生成内容",
};
const batchMode = computed(() => !!options.value?.onboarding_batch);
const requirement = computed(() => props.conversation.requirement_state ?? options.value?.requirement_state);
const ordinary = computed(() => !!requirement.value && !batchMode.value && !revisionOf.value);
const unresolved = computed(() => ordinary.value && !!requirement.value.ask);
const prepared = ref<any>(null);
const savedNotice = ref("");
const seatsPending = computed(() => lines.value.reduce(
  (total, line) => total + Math.max(0, Number(line.quantity || 0) - line.assignee_ids.length), 0,
));
const draftReady = computed(() => !unresolved.value && lines.value.every(
  line => line.item_id && Number.isInteger(line.quantity) && line.quantity >= 1 && line.quantity <= 10 &&
    line.assignee_ids.length <= line.quantity,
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
const complete = computed(() => hasSuggestion.value && !missing.value.length &&
  (!ordinary.value || (draftReady.value && !requirement.value.deferred_assignment)));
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
const itemChoiceLine = computed(() =>
  lines.value.find((line) => !line.item_id) ??
  // An explicit item prompt may correct a prefilled single-item suggestion.
  (lines.value.length === 1 ? lines.value[0] : undefined),
);
function sidepaneSelfNeedsChoice() {
  return props.sidepane && !!(requirement.value?.self_reference || props.explanation?.self_reference) &&
    !!options.value?.self_id;
}
const localAsk = computed(() => {
  if (generated.value || batchMode.value) return null;
  if (ordinary.value && unresolved.value) return null; // Ordinary turn choices live in the conversation.
  const ask = props.explanation?.ask;
  if (ask?.type === "item" && !itemChoiceLine.value) return null;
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
  const type = localAsk.value?.type;
  if (!type) return;
  const line = type === "item" ? itemChoiceLine.value : lines.value.find(
    (line) => type === "person" && line.assignee_ids.length < line.quantity,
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
function restore() {
  if (props.revisionDraft) {
    const draft = props.revisionDraft;
    revisionOf.value = draft.parent_id;
    purpose.value = draft.purpose;
    lines.value = [{item_id: draft.item_id, quantity: draft.target_quantity, assignee_ids: [], reuse: false}];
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
    lines.value = current ? current.lines.map((line: any) => ({ ...line, assignee_ids: [...line.assignee_ids] })) : [{
      item_id: state.item_id ?? (matched.length === 1 ? matched[0].item_id : model?.item_ids?.[0]) ?? "",
      quantity: state.quantity ?? model?.quantity ?? null,
      assignee_ids: [...new Set([...(state.assignee_ids || []), ...(model?.assignee_ids || []), ...named.map((p: any) => p.id)])],
      reuse: !!state.reuse,
    }];
    if (lines.value.length === 1) {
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
async function load() {
  const value = await props.api(
    root + props.conversation.id + "/procurement-options",
  );
  if (!alive) return;
  options.value = value;
  restore();
  if (!ordinary.value && source.value === 'model' && sidepaneSelfNeedsChoice() &&
      lines.value.length === 1 && lines.value[0].quantity === 1) {
    lines.value[0].assignee_ids = lines.value[0].assignee_ids.filter((id: string) => id !== value.self_id);
  }
  if (ordinary.value && value.stock_plan) prepared.value = value.stock_plan;
  if (!props.sidepane && !ordinary.value && props.explanation?.self_reference && lines.value.length === 1 &&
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
  if (props.initialRevisionOf) revisionOf.value = props.initialRevisionOf;
  formOpen.value =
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
async function prepare(saveOnly = false) {
  if (busy.value || exceedsReviewedCapacity.value) return;
  const targetConversationId = props.conversation.id;
  const execute = async () => {
    error.value = "";
    try {
      if (props.conversation.submissions.length && !revisionOf.value)
        throw new Error("已有提交，请选择原申请进入后继方案；聊天不能改原单。");
      if (ordinary.value && (!draftReady.value || (!saveOnly && (
        seatsPending.value || !purpose.value.trim() || requirement.value.deferred_assignment
      )))) throw new Error("请核对数量、商品、用途及使用人。名单未齐时可以保存草稿。");
      if (!ordinary.value && (
        !purpose.value.trim() ||
        lines.value.some(
          (l) =>
            !l.item_id ||
            (!options.value.onboarding_batch &&
              l.quantity !== l.assignee_ids.length),
        )
      ))
        throw new Error(
          "请确认用途、商品及每个席位的使用人；同名人员需按部门和编号明确选择。",
        );
      const signature = JSON.stringify([
        lines.value,
        purpose.value,
        exception.value,
        revisionOf.value,
      ]);
      if (
        !attempt ||
        attempt.signature !== signature ||
        (attempt.body &&
          typeof props.conversation.version === "number" &&
          props.conversation.version > attempt.body.expected_version)
      )
        attempt = {
          signature,
          turn_key: crypto.randomUUID(),
          proposal_key: crypto.randomUUID(),
          version: props.conversation.version,
        };
      if (!attempt.body) {
        const draft = {
          lines: lines.value,
          purpose: purpose.value,
          exception_reason: exception.value,
          revision_of: revisionOf.value,
          payment_proof: props.revisionDraft?.parent_id === revisionOf.value ? props.revisionDraft?.payment_proof
            : savedPayment.value?.parent === revisionOf.value ? savedPayment.value.proof : undefined,
        };
        let savedVersion = attempt.savedVersion as number | undefined;
        if (savedVersion === undefined) {
          const saved = await props.api(
            root + targetConversationId + "/turns",
            post({
              turn_key: attempt.turn_key,
              expected_version: attempt.version,
              content: ordinary.value ? "保存采购草稿" : "已明确采购使用人、商品与数量，准备新方案",
              facts: { procurement_draft: JSON.stringify(draft) },
            }),
          );
          if (!alive || props.conversation.id !== targetConversationId) return;
          savedVersion = saved.version;
          attempt.savedVersion = savedVersion;
          if (typeof savedVersion === "number") {
            emit("version-synced", {
              conversationId: targetConversationId,
              version: savedVersion,
              revision: saved.current_revision ?? null,
            });
          }
        }
        if (ordinary.value) {
          if (saveOnly) {
            savedNotice.value = seatsPending.value
              ? `草稿已保存，还有 ${seatsPending.value} 席待指定。` : "草稿已保存。";
            source.value = "draft";
            if (!requirement.value.deferred_assignment && (requirement.value.reuse || lines.value.some(line => line.reuse))) {
              const result = await props.api(
                root + targetConversationId + "/procurement-prepare",
                post({ expected_version: savedVersion, quote: false }),
              );
              if (!alive || props.conversation.id !== targetConversationId) return;
              prepared.value = { ...result, request: undefined };
            }
            emit("changed");
            return;
          }
          const result = await props.api(
            root + targetConversationId + "/procurement-prepare", post({ expected_version: savedVersion }),
          );
          if (!alive || props.conversation.id !== targetConversationId) return;
          prepared.value = { ...result, request: undefined };
          if (result.status !== "ready") { formOpen.value = true; return; }
          attempt.body = { proposal_key: attempt.proposal_key, expected_version: savedVersion, request: result.request };
        } else {
        const prepared: any[] = [];
        let total = 0;
        let correctionId: string | undefined;
        const original = revisionOf.value ? await props.api("/v1/approval-requests/" + revisionOf.value) : null;
        if (!alive || props.conversation.id !== targetConversationId) return;
        const paymentProof = draft.payment_proof ?? original?.revision_scope?.payment_proof;
        for (const line of lines.value) {
          let originalOrder: string | undefined;
          if (revisionOf.value) {
            const context = original.snapshot.procurement;
            correctionId =
              original.corrections?.find(
                (c: any) => c.source_id === revisionOf.value && !c.result_id,
              )?.id ||
              (revisionOf.value === props.initialRevisionOf
                ? props.initialCorrectionId
                : undefined);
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
          if (!alive || props.conversation.id !== targetConversationId) return;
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
      await props.api(
        root + targetConversationId + "/proposals",
        post(attempt.body),
      );
      if (alive && props.conversation.id === targetConversationId) {
        attempt = null;
        emit("changed");
      }
    } catch (e) {
      if (alive && props.conversation.id === targetConversationId) {
        const apiErr = e instanceof ApiError ? e : null;
        const status =
          apiErr?.status ??
          (typeof (e as any)?.status === "number" ? (e as any).status : undefined);
        const recovery = apiErr?.recovery ?? (e as any)?.recovery;
        const syncedVersion =
          apiErr?.currentVersion ??
          (typeof (e as any)?.current_version === "number"
            ? (e as any).current_version
            : typeof recovery?.current_version === "number"
              ? recovery.current_version
              : undefined);
        const syncedRevision =
          apiErr?.currentRevision !== undefined
            ? apiErr.currentRevision
            : (e as any)?.current_revision !== undefined
              ? (e as any).current_revision
              : recovery?.current_revision;
        if (typeof syncedVersion === "number") {
          emit("version-synced", {
            conversationId: targetConversationId,
            version: syncedVersion,
            revision: syncedRevision,
          });
        }
        const baseMessage = String(e instanceof Error ? e.message : e);
        if (status === 409) {
          attempt = null;
          const code = apiErr?.code ?? (e as any)?.code;
          if (revisionOf.value && code === "procurement_revision_target_exceeds_paid_license") {
            rejectedTarget.value = targetKey.value;
            error.value = "修订未提交：目标超过原单已付许可数量。请调整目标席数后重新核对。";
          } else if (revisionOf.value && code === "procurement_payment_changed") {
            error.value = "修订未提交：原单付款状态已变化。已保留目标，请重新核对原单并取得新方案。";
          } else {
          error.value =
            typeof syncedVersion === "number"
              ? `${baseMessage}（会话版本 ${syncedVersion}，当前填写内容已保留，请重新读取并核对后重试。）`
              : `${baseMessage} 当前填写内容已保留，请重新读取后重试。`;
          }
          emit("conflict", code === "procurement_revision_target_exceeds_paid_license"
            ? {target: targetKey.value, reason: error.value} : undefined);
        } else if (status === 503) {
          error.value = `${baseMessage} 当前填写内容已保留，可直接重试。`;
        } else {
          error.value = baseMessage;
        }
        formOpen.value = true;
        if (status !== undefined && [401, 403, 404, 410].includes(status)) {
          options.value = null;
          lines.value = [];
          attempt = null;
          emit("changed");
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

onMounted(() =>
  load().catch((e) => {
    if (alive) error.value = String(e);
  }),
);
onBeforeUnmount(() => {
  alive = false;
  options.value = null;
  attempt = null;
  lines.value = [];
});
</script>
<template>
  <section :aria-label="sidepane ? '采购办理建议' : '采购方案编辑'">
    <p v-if="error" role="alert">{{ error }}</p>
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
      <p v-if="ordinary && requirement.deferred_assignment" class="suggest-note">先买后分配请在采购工作台核对并提交。</p>
      <template v-if="ordinary && prepared">
        <template v-if="prepared.previous">
          <p v-for="line in prepared.previous.lines" :key="line.item_id">上次方案：{{ itemName(line.item_id) }}，复用 {{ line.reuse }} 席，新购 {{ line.purchase }} 席。</p>
          <p>上次应付 {{ money(prepared.previous.total_cents) }}<span v-if="prepared.total_cents != null">；本次应付 {{ money(prepared.total_cents) }}</span>。</p>
        </template>
        <p v-for="line in prepared.lines" :key="line.item_id">{{ itemName(line.item_id) }}：需求 {{ line.quantity }} 席，拟复用 {{ line.reuse }} 席，缺口 {{ line.purchase }} 席。</p>
        <p v-if="prepared.status === 'topup_required'" role="status">需要你明确是否同意补买缺口。尚未为缺口取正式报价。</p>
        <p v-if="prepared.status === 'condition_not_met'" role="status">当前可复用席位不满足条件，未取新购报价。</p>
        <p v-if="prepared.status === 'inventory_unavailable'" role="status">暂时无法核实可复用席位。</p>
        <p v-if="prepared.status === 'over_budget'" role="status">新增应付 {{ money(prepared.total_cents) }}，超过预算 {{ money(prepared.excess_cents) }}。原需求数量已保留。</p>
      </template>
      <template v-if="!generated && (hasSuggestion || localAsk)">
        <div v-if="localAsk" class="suggest" :data-ask-type="localAsk.type">
          <p class="ask">{{ localAsk.question }}</p>
          <div class="choices">
            <button v-for="option in localAsk.options" :key="option.value" type="button" :disabled="busy" @click="chooseLocal(option.value)">{{ option.label }}</button>
          </div>
        </div>
        <p v-if="selfNotice" class="suggest-note">使用人按"为我"认定为 {{ nameOf(options.self_id) }}，可以改</p>
        <p data-testid="procurement-sentence">
          <b>{{ sourceLabels[source] }}：</b>{{ sentence }}。
        </p>
      </template>
      <div v-if="complete" class="suggest">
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
          :disabled="busy || (!conversation.turns.length && !revisionOf)"
          @click="prepare()"
        >
          按此建议生成办理单
        </button>
      </div>
      <p v-else-if="hasSuggestion && !localAsk" class="suggest-note need">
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
        <label>采购用途<input v-model="purpose" :disabled="busy" /></label>
        <fieldset v-for="(line, index) in lines" :key="index" :disabled="busy">
          <legend>商品 {{ index + 1 }}</legend>
          <label
            >选择商品<select
              v-model="line.item_id"
              aria-label="选择商品"
              :disabled="!!options.onboarding_batch || (ordinary && !!requirement.item_id)"
            >
              <option value="">请选择可信目录商品</option>
              <option
                v-for="item in options.catalog"
                :key="item.item_id"
                :value="item.item_id"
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
              :disabled="!!options.onboarding_batch || (ordinary && (unresolved || requirement.quantity != null))"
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
              :disabled="!!options.onboarding_batch || (ordinary && !!requirement.reuse)"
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
          <p v-if="line.item_id && !ordinary">
            拟复用 {{ line.quantity - allocation(line).purchase }} 席；待报价新购
            {{ allocation(line).purchase }} 席。费用以随后供应方报价为准。
          </p>
          <button v-if="lines.length > 1" @click="lines.splice(index, 1)">
            移除此商品
          </button>
        </fieldset>
        <button
          :disabled="busy || lines.length >= 5 || (ordinary && !!requirement.intent)"
          @click="
            lines.push({
              item_id: '',
              quantity: 1,
              assignee_ids: [],
              reuse: !ordinary,
            })
          "
        >
          增加方案商品
        </button>
        <label
          >例外业务说明（原制度要求时填写）<input
            v-model="exception"
            :disabled="busy"
        /></label>
        <label v-if="conversation.submissions.length || options.requests.length"
          >原申请后继<select v-model="revisionOf" aria-label="原申请后继">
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
        <button v-if="ordinary" type="button" :disabled="busy || !draftReady || !!conversation.submissions.length" @click="prepare(true)">
          保存采购草稿
        </button>
        <button class="step-cta" :disabled="busy || exceedsReviewedCapacity || (!conversation.turns.length && !revisionOf) || (ordinary && (!draftReady || !!seatsPending || !!requirement.deferred_assignment))" @click="prepare()">
          取得报价并预演新方案
        </button>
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
