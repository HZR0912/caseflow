<script setup lang="ts">
import { ref, onMounted, onBeforeUnmount, computed, watch } from "vue";
import { ApiError } from "./session";
const props = defineProps<{
  api: (path: string, init?: RequestInit) => Promise<any>;
  conversation: any;
  modelRun?: any;
  initialCorrectionId?: string;
  retainedCount?: number;
  resumeSeq?: number;
  sidepane?: boolean;
  draftTarget?: HTMLElement | null;
}>();
const emit = defineEmits<{
  changed: [];
  select: [id: string];
  selectCorrection: [id: string];
  "draft-available": [available: boolean];
}>();
const options = ref<any>(null),
  batch = ref<any>(null),
  catalog = ref<any[]>([]);
const people = ref<string[]>([]),
  items = ref<string[]>([]),
  correction = ref("");
const purpose = ref(""),
  exceptionReason = ref(""),
  error = ref(""),
  busy = ref(false);
const uncertainWrite = ref(false);
const versionConflict = ref(false);
const reviewed = ref<any>(null);
const resourceChoices = ref<Record<string, string>>({});
const modelSource = ref<any>(null);
let savedConversationVersion = 0;
let alive = true,
  attempt: any = null,
  correctionTouched = false;
const base = "/v1/assistant/conversations/";
const post = (value: any, key?: string): RequestInit => ({
  method: "POST",
  headers: key ? { "Idempotency-Key": key } : {},
  body: JSON.stringify(value),
});
const selected = computed(
  () =>
    options.value?.people.filter((p: any) =>
      people.value.includes(p.person_id),
    ) || [],
);
const parentCorrection = computed(() =>
  options.value?.corrections.find((c: any) => c.id === correction.value),
);
const directPurchase = computed(() => {
  const c = parentCorrection.value;
  return !batch.value?.item_ids.length && (c
    ? !c.source_demand && c.lines?.some((line: any) => !line.paid)
    : people.value.length === 1 && items.value.length > 0);
});
const fieldsLocked = computed(() => busy.value || uncertainWrite.value);
// 表单是兜底：人员和依据就绪时给出一句话建议并一键生成；需要 HR 先确认或人数太多时才展开。
const formOpen = ref(false);
const generated = computed(() => !!props.conversation.current_revision);
const rootOfBatch = computed(
  () => batch.value?.root_session_id === props.conversation.id,
);
const needsHr = computed(() =>
  selected.value.some(
    (p: any) => !p.ready || Object.keys(p.requested_changes).length,
  ),
);
const settled = computed(
  () =>
    !generated.value &&
    !rootOfBatch.value &&
    !(props.conversation.submissions.length && !correction.value),
);
const complete = computed(
  () =>
    settled.value &&
    !correction.value &&
    selected.value.length > 0 &&
    !needsHr.value &&
    !!purpose.value.trim(),
);
const askPerson = computed(
  () =>
    settled.value &&
    !batch.value &&
    !correction.value &&
    !people.value.length &&
    options.value.people.length > 0 &&
    options.value.people.length <= 6,
);
const sentence = computed(() => {
  const who = selected.value
    .map(
      (p: any) =>
        `${p.display_name}（到岗 ${p.employment_start}，权限截止 ${p.employment_end}，${
          p.permission === "write" ? "读写权限，需安全独立批准" : "只读权限"
        }）`,
    )
    .join("、");
  const extra = items.value.length
    ? "附带采购 " +
      items.value
        .map(
          (id) =>
            catalog.value.find((c: any) => c.item_id === id)?.name || id,
        )
        .join("、") +
      "。"
    : "";
  return `为 ${who} 办理入职账号、邮箱和岗位资源。${extra}`;
});
function refold() {
  formOpen.value =
    !generated.value &&
    !rootOfBatch.value &&
    (!!correction.value ||
      (!complete.value && !askPerson.value && options.value.people.length > 0));
}
watch(
  () => !!options.value && !rootOfBatch.value && (!!correction.value || !!people.value.length ||
    !!items.value.length || !!modelSource.value || formOpen.value ||
    props.conversation.turns.some((turn: any) => !!turn.facts?.onboarding_draft)),
  (available) => { if (props.sidepane) emit("draft-available", available); },
  { immediate: true },
);

function onCorrectionChange() {
  correctionTouched = true;
  emit("selectCorrection", correction.value);
}
watch(
  [() => props.initialCorrectionId, () => props.resumeSeq],
  ([cid, seq], [prevCid, prevSeq]) => {
    if (
      cid &&
      (prevSeq === undefined ||
        seq !== prevSeq ||
        (cid !== prevCid && !correctionTouched))
    ) {
      correction.value = cid;
      formOpen.value = true;
      correctionTouched = false;
    }
  },
  { immediate: true },
);
function time(value: string) {
  return new Date(value).toLocaleString("zh-CN", {
    timeZone: "Asia/Shanghai",
    hour12: false,
  });
}
function blockerLabel(code: string) {
  const labels: Record<string, string> = {
    onboarding_existing_identity_requires_reconciliation:
      "账号或映射已存在，请按原申请核对；需要变更时走原补正流程。",
    onboarding_template_pending_assignment: "岗位模板尚待合法负责人确认。",
    onboarding_template_resource_version_unproven:
      "岗位资源版本尚未核实，请重新核对模板。",
    onboarding_temporary_access_expired:
      "人事记录中的权限期限已过，请由 HR 确认。",
    onboarding_employment_dates_conflict: "人事日期相互冲突，请由 HR 确认。",
  };
  return labels[code] || "当前人事、岗位或授权依据尚未就绪，请进入原流程核对。";
}
async function load() {
  const [o, b] = await Promise.all([
    props.api(base + props.conversation.id + "/onboarding-options"),
    props.api(base + props.conversation.id + "/onboarding-batch"),
  ]);
  if (!alive) return;
  // Catalog is a buyer-authorized original read, not inferred from an HR template.
  try {
    const c = await props.api("/v1/procurement/catalog");
    if (alive) catalog.value = c.items;
  } catch {
    if (alive) catalog.value = [];
  }
  if (!alive) return;
  purpose.value =
    props.conversation.turns.at(-1)?.content || "入职岗位资源准备";
  const saved = [...props.conversation.turns]
    .reverse()
    .find((t: any) => t.facts?.onboarding_draft);
  if (saved) {
    try {
      const d = JSON.parse(saved.facts.onboarding_draft);
      people.value = d.person_ids;
      items.value = d.item_ids;
      if (!correctionTouched) {
        correction.value = props.initialCorrectionId || d.correction_id || "";
      }
      purpose.value = d.purpose;
      exceptionReason.value = d.exception_reason || "";
      modelSource.value = d.model_source || null;
    } catch {
      error.value = "原草稿不可恢复，请重新核对。";
    }
  } else people.value = o.suggested_person_ids;
  if (b && b.root_session_id !== props.conversation.id) {
    const member = b.members.find(
      (m: any) => m.session_id === props.conversation.id,
    );
    if (member) people.value = [member.person_id];
  }
  const latest = props.conversation.turns.at(-1);
  if (saved && latest?.version > saved.version) {
    purpose.value = latest.content;
    if (o.suggested_person_ids.length) people.value = o.suggested_person_ids;
    const found = catalog.value.filter(
      (c: any) =>
        latest.content.includes(c.item_id) || latest.content.includes(c.name),
    );
    if (found.length) items.value = found.map((c: any) => c.item_id);
    if (/取消附带采购|不采购/.test(latest.content)) items.value = [];
  }
  const r = props.modelRun;
  const candidate = r?.result?.decision?.candidate;
  if (
    !b &&
    !correction.value &&
    r?.status === "completed" &&
    ["model", "test_model"].includes(r.mode) &&
    r.source_version === props.conversation.version &&
    candidate?.action === "prepare_onboarding"
  ) {
    const sources = (r.result.observations || [])
      .filter((o: any) => Date.parse(o.expires_at) > Date.now())
      .flatMap((o: any) => o.items)
      .filter((i: any) => candidate.evidence.includes(i.ref));
    const persons = sources.filter((i: any) => i.kind === "person");
    const p =
      persons.length === 1 &&
      o.people.find(
        (p: any) =>
          p.person_id === persons[0].data.person_id &&
          p.version === persons[0].data.version,
      );
    const template =
      p &&
      sources.find(
        (i: any) =>
          i.kind === "template" &&
          i.data.person_id === p.person_id &&
          i.data.template_version === p.template_version,
      );
    if (p && template) {
      people.value = [p.person_id];
      items.value = [
        ...new Set<string>(
          (r.result.decision.facts || [])
            .filter(
              (f: any) =>
                f.field === "item" &&
                sources.some(
                  (i: any) =>
                    i.kind === "item" &&
                    i.ref === f.source &&
                    i.data.item_id === f.value,
                ) &&
                catalog.value.some((i: any) => i.item_id === f.value),
            )
            .map((f: any) => f.value),
        ),
      ];
      modelSource.value = {
        turn_key: r.turn_key,
        source_version: r.source_version,
        action: candidate.action,
        evidence: candidate.evidence,
        person_ids: [...people.value],
        item_ids: [...items.value],
      };
    }
  }
  // Publish only after asynchronous reads and selection restoration have finished.
  // Otherwise a user's visible selection can be overwritten by the pending load.
  options.value = o;
  batch.value = b;
  refold();
}
async function reviewVersion() {
  if (busy.value || !versionConflict.value) return;
  busy.value = true;
  try {
    const latest = await props.api(base + props.conversation.id);
    if (!alive) return;
    if (latest.id !== props.conversation.id || typeof latest.version !== "number" || latest.current_revision || latest.submissions?.length) {
      error.value = "会话已有新方案或提交，请从原记录重新读取并核对。";
      emit("changed");
      return;
    }
    reviewed.value = latest;
  } catch (e: any) {
    if (alive) error.value = e.message || String(e);
  } finally {
    if (alive) busy.value = false;
  }
}
function acceptVersion() {
  if (!reviewed.value || busy.value) return;
  savedConversationVersion = reviewed.value.version;
  reviewed.value = null;
  attempt = null;
  versionConflict.value = false;
  error.value = "";
}
async function perform() {
  if (busy.value || versionConflict.value) return;
  let step: "batch" | "turn" | "quote" | "proposal" | undefined;
  busy.value = true;
  error.value = "";
  try {
    if (props.conversation.submissions.length && !correction.value)
      throw new Error("已有原申请；请先经原流程退回补正，再选择其剩余范围。");
    const c = parentCorrection.value;
    if (c && !c.ready)
      throw new Error("原结果待原键核对，不能重新开户或采购。");
    const ids = c ? [c.person_id] : people.value;
    if (!ids.length || !purpose.value.trim())
      throw new Error("请明确选择 HR 确认人员与用途；同名不能自动选择。");
    if (
      !c &&
      selected.value.some(
        (p: any) => !p.ready || Object.keys(p.requested_changes).length,
      )
    )
      throw new Error(
        "日期、期限、岗位或资源尚需 HR 确认/对账；请核对具体日期与来源后更新可信记录，再重新读取。",
      );
    const signature = JSON.stringify([
      ids,
      items.value,
      correction.value,
      purpose.value,
      directPurchase.value ? exceptionReason.value : "",
      modelSource.value,
    ]);
    if (!attempt || (!uncertainWrite.value && attempt.signature !== signature))
      attempt = {
        signature,
        turn: crypto.randomUUID(),
        proposal: crypto.randomUUID(),
        batchKey: crypto.randomUUID(),
        version: Math.max(props.conversation.version, savedConversationVersion),
      };
    if (ids.length > 1 || attempt.batchInit) {
      step = "batch";
      attempt.batchInit ??= post({
        expected_version: attempt.version,
        person_ids: ids,
        item_ids: items.value,
      }, attempt.batchKey);
      await props.api(base + props.conversation.id + "/onboarding-batch", attempt.batchInit);
      if (alive) {
        uncertainWrite.value = false;
        emit("changed");
      }
      return;
    }
    if (batch.value?.root_session_id === props.conversation.id)
      throw new Error("请进入批次逐人会话，整单采购在关联采购会话办理。");
    if (!attempt.body) {
      const draft = {
        person_ids: ids,
        item_ids: items.value,
        correction_id: correction.value,
        purpose: purpose.value,
        ...(directPurchase.value ? { exception_reason: exceptionReason.value } : {}),
        ...(modelSource.value ? { model_source: modelSource.value } : {}),
      };
      if (attempt.savedVersion === undefined) {
        step = "turn";
        attempt.turnInit ??= post({
          turn_key: attempt.turn,
          expected_version: attempt.version,
          content: "已核对 HR 人员与岗位依据，准备入职方案",
          facts: { onboarding_draft: JSON.stringify(draft) },
        });
        const turn = await props.api(base + props.conversation.id + "/turns", attempt.turnInit);
        if (!alive) return;
        attempt.savedVersion = turn.version;
        savedConversationVersion = turn.version;
        uncertainWrite.value = false;
      }
      step = "quote";
      let procurement: any;
      if (c?.source_demand)
        procurement = { demand_request_id: c.source_demand.request_id };
      else if (batch.value?.item_ids.length) {
        const demand = batch.value.demand?.requests[0];
        if (!demand)
          throw new Error(
            "请先确认并完成整单聚合采购，再办理逐人交付；不能拆成低额采购。",
          );
        procurement = { demand_request_id: demand.id };
      } else {
        const lines: any[] = [];
        let total = 0;
        const requested = c
          ? c.lines
          : items.value.map((id: string) => ({ item_id: id, paid: false }));
        for (const line of requested) {
          const q = line.paid
            ? null
            : await props.api(
                "/v1/procurement/quote",
                post({ item_id: line.item_id, quantity: 1 }),
              );
          if (!alive) return;
          total += q?.total_cents || 0;
          lines.push({
            item_id: line.item_id,
            quantity: 1,
            ...(q ? { quote: q.quote } : {}),
          });
        }
        if (lines.length)
          procurement = {
            purpose: purpose.value,
            lines,
            expected_total_cents: total,
            ...(directPurchase.value && exceptionReason.value.trim() ? { exception_reason: exceptionReason.value.trim() } : {}),
          };
      }
      attempt.body = {
        proposal_key: attempt.proposal,
        expected_version: attempt.savedVersion,
        request: {
          text:
            "请为已确认人员办理入职账号、邮箱及岗位资源。用途：" +
            purpose.value,
          today: options.value.interpretation.server_date,
          target_person_ids: ids,
          auto_execute: true,
          facts: {},
          ...(procurement ? { procurement } : {}),
        },
        ...(correction.value ? { correction_id: correction.value } : {}),
      };
    }
    step = "proposal";
    attempt.proposalInit ??= post(attempt.body);
    await props.api(base + props.conversation.id + "/proposals", attempt.proposalInit);
    if (alive) {
      uncertainWrite.value = false;
      attempt = null;
      emit("changed");
    }
  } catch (e: any) {
    if (alive) {
      error.value = e.message || String(e);
      formOpen.value = true;
      if (e instanceof ApiError && e.status === 409 && !uncertainWrite.value &&
        e.code === "assistant_version_conflict_reload_required") {
        versionConflict.value = true;
        reviewed.value = null;
      } else if (e instanceof ApiError && e.status === 409 && !uncertainWrite.value && step === "proposal" &&
        ["procurement_quote_changed_or_expired", "procurement_lead_exception_explanation_required"].includes(e.code ?? "")) {
        attempt.body = undefined;
        attempt.proposalInit = undefined;
        attempt.proposal = crypto.randomUUID();
        if (e.code === "procurement_lead_exception_explanation_required") {
          error.value = "本部门已有同款采购。请填写例外业务说明，再重新报价。";
        }
      } else if ((step === "turn" || step === "batch" || step === "proposal") &&
        (!(e instanceof ApiError) || e.status < 400 || e.status === 408 || e.status >= 500 || e.status === 409)) {
        uncertainWrite.value = true;
      }
      if ([401, 403, 404, 410].includes(e.status)) {
        options.value = null;
        batch.value = null;
        catalog.value = [];
        people.value = [];
        items.value = [];
        emit("changed");
      }
    }
  } finally {
    if (alive) busy.value = false;
  }
}
async function confirmHr(p: any, template: boolean) {
  if (busy.value || !options.value.can_confirm_hr) return;
  busy.value = true;
  error.value = "";
  try {
    const changes = p.requested_changes;
    let path = options.value.hr_confirmation_api;
    let body: any = {
      person_id: p.person_id,
      display_name: p.display_name,
      username: p.username,
      job_role: changes.role || p.job_role,
      employment_start: changes.start_date || p.employment_start,
      employment_end: changes.end_date || p.employment_end,
      expected_version: p.version,
    };
    if (template) {
      path = options.value.template_confirmation_api;
      const candidates = (p.allowed_resources || []).filter(
        (r: any) => r.name === changes.resource_change,
      );
      const choice =
        resourceChoices.value[p.person_id] ||
        (candidates.length === 1 ? candidates[0].id : "");
      const r = (p.allowed_resources || []).find((v: any) => v.id === choice);
      if (changes.resource_change && !r)
        throw new Error("请明确选择已授权资源；同名或未知资源不能猜选。");
      body = {
        department_id: p.department_id,
        job_role: p.job_role,
        repo_id: r?.kind === "repo_id" ? r.id : p.repo_id,
        project_id: r?.kind === "project_id" ? r.id : p.project_id,
        email_domain: p.email_domain,
        permission: changes.permission || p.permission,
        expected_version: p.template_version,
      };
    }
    await props.api(path, { method: "PUT", body: JSON.stringify(body) });
    if (alive) {
      attempt = null;
      await load();
    }
    if (alive) {
      emit("changed");
    }
  } catch (e: any) {
    if (alive) {
      error.value = e.message;
      if ([401, 403, 404, 410].includes(e.status)) {
        options.value = null;
        people.value = [];
        items.value = [];
        emit("changed");
      }
    }
  } finally {
    if (alive) busy.value = false;
  }
}
onMounted(() =>
  load().catch((e) => {
    if (alive) {
      options.value = null;
      error.value = e.message;
    }
  }),
);
onBeforeUnmount(() => {
  alive = false;
  options.value = null;
  batch.value = null;
  catalog.value = [];
  people.value = [];
  items.value = [];
});
</script>
<template>
  <section :aria-label="sidepane ? '入职办理建议' : '入职方案编辑'">
    <p v-if="error" role="alert">{{ error }}</p>
    <template v-if="versionConflict">
      <button :disabled="busy" @click="reviewVersion">重新读取入职会话</button>
      <template v-if="reviewed">
        <p>会话版本 {{ reviewed.version }}：{{ reviewed.turns?.at(-1)?.content }}</p>
        <button :disabled="busy" @click="acceptVersion">已核对，保留当前填写内容</button>
      </template>
    </template>
    <template v-if="options">
      <p v-if="modelSource" aria-label="模型建议关联" class="suggest-note">
        已采用查证建议 {{ modelSource.action }} · {{ modelSource.turn_key }}；
        人员与商品已带入，生成前仍按当前 HR 与岗位依据核对。
      </p>
      <p v-for="(value, field) in options.interpretation.proposed" :key="field">
        用户提出
        {{
          field === "start_date"
            ? "到岗日期"
            : field === "end_date"
              ? "权限截止日期"
              : field === "permission"
                ? "权限级别"
                : field === "resource_change"
                  ? "岗位资源"
                  : "岗位"
        }}：{{ value }}；请核对具体日期，HR 确认后才可采用。
      </p>
      <p v-if="!options.people.length">
        等待 HR 确认人员与岗位；没有可信记录，未创建账号或申请。
      </p>
      <a :href="options.hr_entry">进入原入职入口</a>
      <p v-if="!options.people.length">
        HR 可使用原人事确认接口 {{ options.hr_confirmation_api }} 与岗位模板接口
        {{ options.template_confirmation_api }}
        维护事实。当前会话未创建人事记录或外部通知任务。
      </p>
      <template v-if="batch">
        <p>批次 {{ batch.id }} · 逐人独立申请；相关采购整单聚合。</p>
        <button
          v-if="batch.root_session_id !== conversation.id"
          @click="emit('select', batch.root_session_id)"
        >
          查看批次进度
        </button>
        <button
          v-if="batch.demand"
          @click="emit('select', batch.demand.session_id)"
        >
          办理整单聚合采购
        </button>
        <ul>
          <li v-for="member in batch.members" :key="member.person_id">
            <button @click="emit('select', member.session_id)">
              办理
              {{
                options.people.find(
                  (p: any) => p.person_id === member.person_id,
                )?.display_name || member.person_id
              }}
            </button>
            · {{ member.requests.at(-1)?.status || "尚未提交" }}
            <a
              v-for="r in member.requests"
              :key="r.id"
              :href="'/approvals#request/' + r.id"
              >{{ r.id }}</a
            >
          </li>
        </ul>
      </template>
      <p v-if="generated" class="suggest-note">
        办理单已生成，请在办理单里核对并确认。需要调整时展开下面的表单重新生成。
      </p>
      <div v-else-if="complete" class="suggest">
        <p>
          <b>{{ modelSource ? "模型建议" : "按 HR 已确认的记录" }}：</b
          >{{ sentence }}
        </p>
        <p class="suggest-note">
          点击后核对 HR 与岗位依据并生成办理单；你确认前不创建账号、不授权。
        </p>
        <button
          type="button"
          class="step-cta"
          :disabled="busy || versionConflict"
          @click="perform"
        >
          {{ people.length > 1 ? "按此建议建立逐人批次" : "按此建议生成办理单" }}
        </button>
      </div>
      <div v-else-if="askPerson" class="suggest">
        <p class="ask">为谁办理入职？</p>
        <div class="choices">
          <button
            v-for="p in options.people"
            :key="p.person_id"
            type="button"
            :disabled="busy"
            @click="people = [p.person_id]"
          >
            {{ p.display_name }}（{{ p.department_id }}，{{ p.job_role }}）
          </button>
        </div>
      </div>
      <p v-else-if="settled && needsHr" class="suggest-note need">
        所选人员的日期、岗位或资源还需 HR 确认，请在下面的表单里核对。
      </p>
      <Teleport v-if="!sidepane || draftTarget" :to="draftTarget || undefined" :disabled="!sidepane">
      <component
        :is="sidepane ? 'section' : 'details'"
        :class="sidepane ? 'draft-fields' : 'form-fallback'"
        :aria-label="sidepane ? '入职方案编辑' : undefined"
        :open="sidepane ? undefined : formOpen"
        @toggle="formOpen = ($event.target as HTMLDetailsElement).open"
      >
        <summary v-if="!sidepane">
          {{
            generated
              ? "修改并重新生成"
              : complete || askPerson
                ? "修改建议"
                : "改用表单填写"
          }}
        </summary>
        <p class="suggest-note">
          人员、岗位和期限来自 HR 已确认的记录；服务端日期
          {{ options.interpretation.server_date }}（Asia/Shanghai）。
        </p>
        <label
          >确认入职人员<select
            v-model="people"
            multiple
            :disabled="fieldsLocked || !!batch"
          >
            <option
              v-for="p in options.people"
              :key="p.person_id"
              :value="p.person_id"
            >
              {{ p.display_name }} · {{ p.department_id }} · {{ p.job_role }} ·
              {{ p.person_id }}
            </option>
          </select></label
        >
        <article v-for="p in selected" :key="p.person_id">
          <p>
            {{ p.display_name }} · 到岗 {{ p.employment_start }} · 权限截止
            {{ p.employment_end }} ·
            {{
              p.permission === "write"
                ? "读写，高危需安全独立批准"
                : "只读，普通主管关口"
            }}
          </p>
          <p>
            来源：HR {{ p.confirmed_by }} · {{ time(p.confirmed_at) }} · 人事 v{{
              p.version
            }}
            / 岗位模板 v{{ p.template_version ?? "待配置" }}
          </p>
          <ul>
            <li v-for="r in p.resources" :key="r.id">
              {{ r.kind === "repos" ? "代码仓库" : "工单项目" }}：{{
                r.name || "名称未知"
              }}
              · 当前可信模板
            </li>
          </ul>
          <p v-if="!p.ready || Object.keys(p.requested_changes).length">
            待确认或对账：{{
              p.blocker
                ? blockerLabel(p.blocker)
                : "用户修改与当前 HR 事实不同，请先由 HR 确认日期、期限或岗位模板。"
            }}
          </p>
          <template
            v-if="
              options.can_confirm_hr && Object.keys(p.requested_changes).length
            "
          >
            <p>
              以下操作以当前 HR
              身份更新原可信记录，采用原乐观版本检查；不是方案批准。
            </p>
            <button
              v-if="
                p.requested_changes.start_date ||
                p.requested_changes.end_date ||
                p.requested_changes.role
              "
              :disabled="busy"
              @click="confirmHr(p, false)"
            >
              以当前 HR 身份确认所选人事日期与岗位
            </button>
            <template
              v-if="
                p.requested_changes.permission ||
                p.requested_changes.resource_change
              "
            >
              <label v-if="p.requested_changes.resource_change"
                >明确选择授权岗位资源<select
                  v-model="resourceChoices[p.person_id]"
                >
                  <option value="">请选择，不能接管未知资源</option>
                  <option
                    v-for="r in p.allowed_resources"
                    :key="r.id"
                    :value="r.id"
                  >
                    {{ r.name || "名称未知" }} ·
                    {{ r.kind === "repo_id" ? "代码仓库" : "工单项目" }}
                  </option>
                </select></label
              >
              <button :disabled="busy" @click="confirmHr(p, true)">
                确认岗位模板变更（影响同岗人员）
              </button>
            </template>
          </template>
        </article>
        <label
          >入职采购用途<input v-model="purpose" maxlength="500" :disabled="fieldsLocked"
        /></label>
        <label
          >附带采购商品<select
            v-model="items"
            multiple
            :disabled="fieldsLocked || !!batch || !!correction"
          >
            <option
              v-for="item in catalog"
              :key="item.item_id"
              :value="item.item_id"
            >
              {{ item.name }} · {{ item.vendor }}
            </option>
          </select></label
        >
        <label v-if="directPurchase">
          例外业务说明<input v-model="exceptionReason" maxlength="500" :disabled="fieldsLocked" />
        </label>
        <p v-if="people.length > 1">
          将先创建持久批次；每项商品按全部入职人数报价与独立财务规则审批，不能逐人拆金额。
        </p>
        <label
          >继续原入职补正<select v-model="correction" :disabled="fieldsLocked" @change="onCorrectionChange">
            <option value="">新需求（未提交时）</option>
            <option v-for="c in options.corrections" :key="c.id" :value="c.id">
              {{ c.source_id }} ·
              {{ c.ready ? "原键核对完成，可续办剩余范围" : "待原键核对" }}
            </option>
          </select></label
        >
        <p v-if="parentCorrection">
          保留原效果 {{ parentCorrection.retained_count ?? "未知" }} 项 · 已付
          {{ ((parentCorrection.paid_cents || 0) / 100).toFixed(2) }}
          元；仅对剩余范围重新确认与批准。
        </p>
        <p v-if="correction" class="suggest-note">
          保留已办成的 {{ parentCorrection?.retained_count ?? retainedCount ?? 0 }} 项，本次只办剩余部分
        </p>
        <button class="step-cta" :disabled="busy || versionConflict || !options.people.length" @click="perform">
          {{ people.length > 1 ? "建立逐人关联批次" : "核对依据并预演入职方案" }}
        </button>
      </component>
      </Teleport>
    </template>
    <p v-else-if="!error">正在读取当前授权 HR 与岗位依据</p>
  </section>
</template>
<style scoped>
select,
input {
  width: 100%;
  box-sizing: border-box;
}
article {
  margin-block: 16px;
}
li {
  margin-block: 8px;
}
p,
a {
  overflow-wrap: anywhere;
}
</style>
