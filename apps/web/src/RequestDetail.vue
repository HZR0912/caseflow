<script setup lang="ts">
import { computed, onUnmounted, ref, toRefs, watch } from "vue";
import BusinessSummary from './BusinessSummary.vue';
import ProcurementOutcome from './ProcurementOutcome.vue';
import SeatRebindForm from './SeatRebindForm.vue';
import SeatRefundForm from './SeatRefundForm.vue';
import ActionPanel from './ActionPanel.vue';
import Card from './Card.vue';
import BackgroundPanel from "./BackgroundPanel.vue";
import ReconciliationPanel from "./ReconciliationPanel.vue";
import EvidenceExcerpt from "./EvidenceExcerpt.vue";
import UiIcon from "./UiIcon.vue";
import StageTimeline from "./StageTimeline.vue";
import PlanDag from "./PlanDag.vue";
import CorrectionPanel from "./CorrectionPanel.vue";
import { ApiError, capabilities, token } from "./session";
import {
  labels,
  risks,
  memorySources,
  displayStatus,
  statusTone,
  statusKey,
  requestTitle,
  stageName,
  nextAction,
  operationName,
  waitingReason,
  fmt,
  isProcurementClosed,
  manualClosureLabel,
  useManualClosure,
  type Approval,
  type Identity,
  type OnboardingContext,
} from "./workflow";
const props = defineProps<{
  selected: Approval;
  identity: Identity;
  busy: boolean;
  api: (path: string, init?: RequestInit) => Promise<any>;
  eventAccessDenied?: boolean;
}>();
const { selected, identity, busy } = toRefs(props);
const reason = defineModel<string>("reason", { default: "" });
const backgroundState = defineModel<string>("backgroundState", { default: "" });
const emit = defineEmits<{
  decide: [value: "approve" | "reject"];
  execute: [];
  cancel: [reason: string];
  recover: [];
  refresh: [];
  seatRefundTodoChanged: [];
  back: [];
  new: [];
  correction: [record: any];
  manualClosed: [detail: Approval];
}>();
const reconciliationClosed = ref(false);
const procurementClosed = computed(() => isProcurementClosed(selected.value));
const {
  eligible: canManualClose, reason: closureReason, error: closureError,
  pending: closingManually, submit: closeManually,
} = useManualClosure(() => selected.value, () => JSON.stringify(identity.value), props.api);
async function submitManualClosure() {
  if (busy.value) return;
  const detail = await closeManually();
  if (detail) emit('manualClosed', detail);
}
const cancellationReason = ref("");
const audit = ref<{ items?: any[]; error?: string }>({});
const auditVerify = ref<any>(null);
const assistantLink = ref<string | null>(null);
let auditGeneration = 0;
watch(
  () => [
    props.selected.id,
    JSON.stringify(props.identity),
    JSON.stringify(capabilities.value),
  ],
  async () => {
    auditGeneration++;
    const generation = auditGeneration;
    assistantLink.value = null;
    audit.value = {};
    auditVerify.value = null;
    reconciliationClosed.value = false;
    try {
      const result = await props.api(`/v1/workspace/requests/${props.selected.id}/assistant-link`);
      if (generation === auditGeneration) assistantLink.value = result?.conversation_id || null;
    } catch { /* Business visibility does not grant conversation access. */ }
  },
  { immediate: true },
);
onUnmounted(() => auditGeneration++);
const delivery = computed(() => selected.value.business?.delivery ?? selected.value.procurement_result);
const hasSeatProjection = computed(() => delivery.value && Object.hasOwn(delivery.value, 'historical_deliveries'));
const allocationScope = computed(() => JSON.stringify([selected.value.id, identity.value, token.value]));
const checkingAllocation = ref(false), allocationNotice = ref(''), allocationError = ref(''), allocationDenied = ref(false);
let allocationGeneration = 0;
watch(allocationScope, () => {
  allocationGeneration++;
  checkingAllocation.value = allocationDenied.value = false;
  allocationNotice.value = allocationError.value = '';
}, { flush: 'sync' });
onUnmounted(() => allocationGeneration++);
const canCheckAllocation = computed(() => !procurementClosed.value && !allocationDenied.value &&
  (selected.value as Approval & { can_check_allocation?: boolean }).can_check_allocation === true);
async function checkAllocation() {
  if (!canCheckAllocation.value || checkingAllocation.value || busy.value) return;
  const ticket = ++allocationGeneration;
  checkingAllocation.value = true;
  allocationNotice.value = allocationError.value = '';
  try {
    const result = await props.api(`/v1/procurement/requests/${encodeURIComponent(selected.value.id)}/allocation-check`, { method: 'POST' });
    if (ticket !== allocationGeneration) return;
    allocationNotice.value = result?.verification?.outcome === 'verified_delivered' ? '已核实原席位交付。' :
      result?.verification?.outcome === 'verified_not_committed' ? '已核实原分配未成功。' : '已核对原分配状态，请查看最新原申请。';
    emit('refresh');
  } catch (e) {
    if (ticket !== allocationGeneration) return;
    if (e instanceof ApiError && [401, 403, 404].includes(e.status)) allocationDenied.value = true;
    allocationError.value = '暂无法核对原分配结果。未提交退席或重发分配。';
  } finally { if (ticket === allocationGeneration) checkingAllocation.value = false; }
}
type RebindCase = { case_id: string; status: string; request_ref?: { kind: string; id: string } };
const rebindCases = ref<RebindCase[]>([]), activeRebindCase = ref(''), rebindReadError = ref(false), readingRebind = ref(false);
let rebindGeneration = 0;
async function readRebindCases() {
  if (!hasSeatProjection.value) return;
  const generation = ++rebindGeneration;
  readingRebind.value = true;
  rebindReadError.value = false;
  try {
    const result = await props.api(`/v1/procurement/requests/${encodeURIComponent(selected.value.id)}/seat-rebinds`);
    if (generation === rebindGeneration) {
      rebindCases.value = Array.isArray(result?.items) ? result.items : [];
      if (!rebindCases.value.some((row) => row.case_id === activeRebindCase.value)) activeRebindCase.value = '';
    }
  } catch {
    if (generation === rebindGeneration) {
      rebindCases.value = [];
      activeRebindCase.value = '';
      rebindReadError.value = true;
    }
  } finally {
    if (generation === rebindGeneration) readingRebind.value = false;
  }
}
watch([() => selected.value.id, () => JSON.stringify(identity.value), () => props.api, hasSeatProjection, token], () => {
  rebindGeneration++;
  rebindCases.value = [];
  activeRebindCase.value = '';
  readingRebind.value = rebindReadError.value = false;
  void readRebindCases();
}, { immediate: true, flush: 'sync' });
onUnmounted(() => rebindGeneration++);
function rebindSettled(receipt: RebindCase) {
  rebindCases.value = rebindCases.value.map((row) => row.case_id === receipt.case_id ? receipt : row);
}
const auditLabels: Record<string, string> = {
  "approval.submit": "提交审批",
  "approval.decide": "作出审批决定",
  "execution.start": "开始办理",
};
async function loadAudit() {
  if (audit.value.items || audit.value.error) return;
  const current = auditGeneration;
  try {
    const result = await props.api(
      "/v1/audit/chain?request_id=" + encodeURIComponent(selected.value.id),
    );
    if (current === auditGeneration) audit.value = { items: result.items };
  } catch (e) {
    if (current !== auditGeneration) return;
    audit.value = {
      error: e instanceof Error ? e.message : "审计记录读取失败",
    };
  }
}
async function verifyAudit() {
  const current = auditGeneration;
  auditVerify.value = null;
  try {
    const result = await props.api("/v1/audit/verify");
    if (current === auditGeneration) auditVerify.value = result;
  } catch (e) {
    if (current !== auditGeneration) return;
    auditVerify.value = {
      valid: false,
      reason: e instanceof Error ? e.message : "校验失败",
    };
  }
}
const canDecide = computed(
  () =>
    identity.value.can_review &&
    selected.value.requester !== identity.value.id &&
    selected.value.status === "awaiting_approval" &&
    !selected.value.expired &&
    !selected.value.decision &&
    // 服务端已经算过资格；这里再挡一层"待指派"，
    // 避免在缺少合格审批人的部门里给任何人一个无效的批准按钮。
    selected.value.routing_status !== "pending_assignment",
);
const stageCanDecide = computed(() =>
  selected.value.workflow_version === 2
    ? Boolean(selected.value.can_decide) && canDecide.value
    : canDecide.value,
);
const steps = computed<any[]>(() => selected.value.snapshot?.plan?.steps ?? []);
const diffRows = computed(() => selected.value.snapshot?.preview?.steps ?? []);
const previewStatusLabels: Record<string, string> = {
  ok: "预演通过",
  conflict: "预演冲突",
  skipped: "等待前置步骤",
  pending_financial_review: "待财务核验",
  pending_resource_review: "待资源核验",
};
const permissionNames: Record<string, string> = {
  read: "只读",
  write: "读写",
  admin: "管理员",
};
const facts = computed(() => selected.value.snapshot?.facts ?? {});
const lifecycle = computed(() => selected.value.snapshot?.lifecycle);
const roleTemplates = computed(
  () => lifecycle.value?.role_change_templates?.templates ?? [],
);
const onboarding = computed<OnboardingContext | undefined>(
  () => selected.value.snapshot?.onboarding_p5,
);
const onboardingNotEffective = computed(
  () =>
    Boolean(onboarding.value?.effective_at) &&
    Date.parse(onboarding.value!.effective_at) > Date.now(),
);
const stage = computed(() =>
  selected.value.execution?.status === "succeeded"
    ? 4
    : selected.value.execution
      ? 2
      : selected.value.decision?.decision === "approve"
        ? 2
        : 1,
);
const terminal = computed(() =>
  ["rejected", "expired"].includes(statusKey(selected.value)),
);
const operationGroups = computed(() =>
  Object.entries(
    steps.value.reduce((result: Record<string, number>, step: any) => {
      const name = operationName(step.operation);
      result[name] = (result[name] ?? 0) + 1;
      return result;
    }, {}),
  ),
);
const stepName = (id: string) => {
  const step = steps.value.find((s: any) => s.id === id);
  return step ? operationName(step.operation) : id;
};
const gateName = (id?: string | null) => stageName(selected.value, id);
const gateTitle = (gate: { gate_id: string }) => {
  if (lifecycle.value)
    return `${gateName(gate.gate_id)} · ${gate.gate_id === "foundation" ? "部门主管" : gate.gate_id === "finance" ? "独立财务审批人" : "独立安全审批人"}`;
  const procurement = selected.value.snapshot?.procurement;
  if (procurement) {
    return gate.gate_id === "finance"
      ? "采购付款 · 独立财务审批"
      : "采购业务确认 · 直属主管";
  }
  if (["hr", "hr_confirmation"].includes(gate.gate_id))
    return "HR 人事与日期确认";
  if (["security", "access"].includes(gate.gate_id))
    return "高危权限 · 独立安全审批人";
  return "基础账号与邮箱 · 直属主管";
};
const requiredCapabilities = (gate: NonNullable<Approval["gates"]>[number]) =>
  (gate.contract?.required_capabilities ?? []).map(capabilityName).join("、") ||
  "按冻结计划校验职责";
const capabilityName = (value: string) =>
  ({
    "team_lead.approve": "部门主管审批",
    "security_admin.approve": "安全职责审批",
    "hr.confirm": "HR 人事确认",
    "finance.approve": "财务职责审批",
  })[value] || "对应职责审批";
const decide = (choice: "approve" | "reject") => emit("decide", choice);
const execute = () => emit("execute");
const recover = () => emit("recover");
const refreshProgress = () => emit("refresh");

// P8：业务视角的流程图。节点是"申请 → 各审批关口 → 各办理步骤"，
// 状态来自服务端事实；没有 DAG 数据时退回四段式阶段条。
const flowNodes = computed(() => {
  const gates = selected.value.gates ?? [];
  const executed = new Map(
    (selected.value.execution?.steps ?? []).map((s: any) => [s.step_id, s]),
  );
  const steps = (selected.value.snapshot?.plan?.steps ?? []).map((s: any) => ({
    id: s.id,
    operation: s.operation,
    depends_on: s.depends_on ?? [],
    risk: s.risk,
    reversibility: s.reversibility,
    saga_group: s.saga_group,
    rollback: s.rollback,
    result: executed.get(s.id)?.status,
    attempts: executed.get(s.id)?.attempts,
  }));
  return {
    gates: gates.map((g: any) => ({
      id: g.gate_id,
      title: stageName(selected.value, g.gate_id),
      status: g.decision?.decision ?? g.status,
      actor: g.decision?.actor,
    })),
    steps,
  };
});
const currentOwner = computed(() => {
  if (reconciliationClosed.value || procurementClosed.value) return "已人工结案，处理记录保留在下方";
  if (selected.value.followup)
    return selected.value.followup.candidate_ids.length
      ? `${selected.value.followup.candidate_ids.join("、")} · 核对原操作收据`
      : "待组织管理员配置合格核对人员；原效果保留，禁止换键重办";
  if (selected.value.status === "awaiting_approval")
    return selected.value.candidate_ids?.join("、") || "待指派";
  if (["pending_assignment"].includes(selected.value.status))
    return "组织管理员指派";
  if (["queued", "running"].includes(selected.value.status))
    return "后台自动办理";
  if (
    ["blocked", "expired", "cancelled", "rejected"].includes(
      selected.value.status,
    ) &&
    selected.value.execution?.steps?.some((step) => step.attempts || step.key)
  )
    return `申请人 ${selected.value.requester} 跟进；已发生效果需由有核对权限的处理人确认`;
  return "—";
});
const currentGateTitle = computed(() =>
  selected.value.current_gate
    ? gateTitle(
        (selected.value.gates ?? []).find(
          (g: any) => g.gate_id === selected.value.current_gate,
        ) ?? { gate_id: selected.value.current_gate },
      )
    : "—",
);
const stepLabel = (status?: string) =>
  status ? (labels[status] ?? status) : "尚未办理";

// 审批卡只列本关口会实际执行的步骤和与决策有关的可信事实；
// 金额来自冻结快照或报价绑定，不从前端当前价格推算。
const approvalScope = computed(() => {
  const gate = (selected.value.gates ?? []).find(
    (g: any) => g.gate_id === selected.value.current_gate,
  );
  if (gate?.contract?.confirmation_only) {
    if (selected.value.snapshot?.onboarding_p5?.continuation) {
      return "补正业务确认：核对剩余权限用途，保留原收据证明的已开通资源；本关不执行工具，后续高风险权限仍需独立安全批准";
    }
    return "业务确认：核对业务必要性、商品/金额、使用人和费用归属；本关无资金效果，后续仍需独立财务批准";
  }
  const ids: string[] = gate?.contract?.steps
    ? Object.keys(gate.contract.steps)
    : [];
  if (!ids.length) return "本关口没有待执行的步骤";
  const names = steps.value
    .filter((s: any) => ids.includes(s.id))
    .map((s: any) => operationName(s.operation));
  return [...new Set(names)].join("、") || "本关口没有待执行的步骤";
});
const approvalFacts = computed(() => {
  const rows: { label: string; value: string }[] = [];
  const procurement = selected.value.snapshot?.procurement;
  const facts = selected.value.snapshot?.facts ?? {};
  const refundAmount = procurement?.refund?.amount_cents;
  if (Number.isInteger(refundAmount)) {
    rows.push({
      label: "退款金额",
      value: `¥${(refundAmount / 100).toFixed(2)}（CNY） · 原订单 ${procurement.refund.order_id || "—"}`,
    });
    rows.push({
      label: "原付款凭证",
      value: procurement.refund.payment_receipt_key || "缺少凭证，无法核验",
    });
  } else if (Number.isInteger(procurement?.total_cents)) {
    if (procurement.source_revision)
      rows.push({
        label: "整单审批分级金额（含原已付）",
        value:
          (
            Math.max(
              procurement.approval_total_cents ?? 0,
              procurement.total_cents + procurement.source_revision.paid_cents,
            ) / 100
          ).toFixed(2) + " 元；原订单和已交付席位保留",
      });
    if (procurement.source_revision)
      rows.push({
        label: "原需求已付金额",
        value: `¥${((procurement.source_demand?.total_cents ?? procurement.source_revision.paid_cents) / 100).toFixed(2)}（CNY）`,
      });
    rows.push({
      label: procurement.source_revision
        ? selected.value.status === "succeeded"
          ? "本版本获批应付金额"
          : "本次待付金额"
        : "审批金额",
      value: `¥${(procurement.total_cents / 100).toFixed(2)}（CNY）${procurement.total_cents === 0 ? " · 复用原合法许可，本次无扣款" : ""}`,
    });
  } else if (procurement) {
    rows.push({ label: "审批金额", value: "缺少可信金额，无法核验" });
  }
  if (procurement?.quotes?.length)
    rows.push({
      label: "商品",
      value: procurement.quotes
        .map((q: any) => `${q.name || q.item_id} × ${q.quantity ?? "未知"}`)
        .join("、"),
    });
  if (procurement?.department_id)
    rows.push({ label: "费用归属部门", value: procurement.department_id });
  if (onboarding.value && procurement)
    rows.push({
      label: "入职采购范围",
      value: "关联整单采购金额；本次按已确认人员领取原许可，已购许可不重复扣款",
    });
  const targets = facts.employees?.length
    ? `${facts.employees.length} 人`
    : procurement?.assignments
      ? Object.values(procurement.assignments)
          .flat()
          .map((p: any) => p.person_id)
          .filter(Boolean)
          .join("、") || "未指定使用人"
      : selected.value.snapshot?.lifecycle?.subject_id
        ? selected.value.snapshot.lifecycle.subject_id
        : "";
  if (targets) rows.push({ label: "目标对象", value: targets });
  const high = steps.value.filter((s: any) => s.risk === "high").length;
  if (steps.value.length)
    rows.push({
      label: "风险",
      value: `${steps.value.length} 项操作，其中高风险 ${high} 项`,
    });
  return rows;
});
const policyBasis = computed(() => {
  const evidence = selected.value.snapshot?.evidence ?? [];
  if (!evidence.length) return "";
  return evidence
    .slice(0, 3)
    .map((e: any) => e.policy_version || e.title || e.chunk_id)
    .filter(Boolean)
    .join(" · ");
});
</script>
<template>
  <article class="detail-page">
    <button
      class="text-button back-link"
      :disabled="busy"
      @click="emit('back')"
    >
      <UiIcon name="back" :size="17" /> 返回申请列表
    </button>
    <div class="page-heading">
      <div>
        <p class="eyebrow">申请详情 · {{ selected.id.slice(0, 8) }}</p>
        <h1>{{ requestTitle(selected) }}</h1>
        <p class="muted">
          申请人 {{ selected.requester }} · 审批有效至
          {{ fmt(selected.expires_at) }}
        </p>
      </div>
      <span class="badge" :class="statusTone(selected)">{{
        displayStatus(selected)
      }}</span>
    </div>
    <ol class="form-stepper progress-steps" aria-label="办理阶段">
      <li
        v-for="(title, index) in ['提交申请', '主管审批', '正式办理', '完成']"
        :key="title"
        :class="{
          complete: stage > index || stage === 4,
          current: stage === index && !terminal,
        }"
        :aria-current="stage === index ? 'step' : undefined"
      >
        <span
          ><UiIcon
            v-if="stage > index || stage === 4"
            name="check"
            :size="16"
          /><template v-else>{{ index + 1 }}</template></span
        >{{ title }}
      </li>
    </ol>
    <div class="next-action" :class="statusTone(selected)">
      <UiIcon
        :name="statusTone(selected) === 'attention' ? 'alert' : 'clock'"
      />
      <div>
        <strong>{{
          reconciliationClosed ? manualClosureLabel : displayStatus(selected)
        }}</strong>
        <p>
          {{
            reconciliationClosed
              ? "已保存处理结论，原办理结果保留在下方。"
            : selected.business?.progress.next_action || nextAction(selected, identity)
          }}
        </p>
      </div>
      <button
        v-if="terminal"
        class="quiet"
        :disabled="busy"
        @click="emit('new')"
      >
        重新填写申请
      </button>
    </div>
    <form v-if="canManualClose" aria-label="人工结案" @submit.prevent="submitManualClosure">
      <h3>人工结案</h3>
      <label>结案原因<textarea v-model="closureReason" required maxlength="1000" :disabled="busy || closingManually" /></label>
      <button type="submit" :disabled="busy || closingManually || !closureReason.trim()">确认人工结案</button>
      <p v-if="closureError" role="alert">{{ closureError }}</p>
    </form>
    <CorrectionPanel
      :key="selected.id"
      :record="selected"
      kind="approval"
      :api="api"
      :can-return="!procurementClosed && (selected.can_return_correction ?? stageCanDecide)"
      :requester="!procurementClosed && selected.requester === identity.id"
      :disabled="busy || closingManually"
      @refresh="emit('refresh')"
      @resume="emit('correction', $event)"
    />

    <a v-if="assistantLink" :href="`#/assistant/${assistantLink}`" class="back-link">回助手</a>
    <section v-if="canCheckAllocation || allocationNotice || allocationError" aria-label="原分配结果核对">
      <button v-if="canCheckAllocation" type="button" class="quiet-btn" :disabled="busy || checkingAllocation" @click="checkAllocation">核对原分配结果</button>
      <p v-if="allocationNotice" role="status">{{ allocationNotice }}</p>
      <p v-if="allocationError" role="alert">{{ allocationError }}</p>
    </section>
    <SeatRefundForm v-if="hasSeatProjection" :key="`seat-refunds:${selected.id}`" :api="api" :request-id="selected.id"
      :identity-key="JSON.stringify(identity)" :disabled="busy"
      @finance-action-completed="emit('seatRefundTodoChanged')" />
    <section v-if="hasSeatProjection" aria-label="席位改绑进度">
      <h2>席位改绑进度</h2>
      <p v-if="rebindReadError" role="status">暂无法读取改绑受理记录。</p>
      <p v-else-if="!readingRebind && !rebindCases.length">没有可见的改绑受理记录。</p>
      <ul v-if="rebindCases.length && !readingRebind">
        <li v-for="row in rebindCases" :key="row.case_id">
          <template v-if="row.status === 'submitted' && row.request_ref?.kind === 'approval'">
            已生成改绑审批 · <a :href="`#/workspace/requests/${encodeURIComponent(row.request_ref.id)}`">查看审批 {{ row.request_ref.id }}</a>
          </template>
          <template v-else>
            {{ row.status === 'submitted' ? '受理已转审批' : row.status === 'pending_asset_review' ? '等待资产办理人核实' : row.status === 'rejected' ? '受理已拒绝' : '状态待核对' }} ·
            <button type="button" class="quiet-btn" :disabled="busy" @click="activeRebindCase = row.case_id">查看受理单 {{ row.case_id }}</button>
          </template>
        </li>
      </ul>
      <button type="button" class="quiet-btn" :disabled="busy || readingRebind" @click="readRebindCases">刷新改绑进度</button>
      <SeatRebindForm v-if="activeRebindCase" :key="activeRebindCase" :api="api" :source-request-id="selected.id"
        :case-id="activeRebindCase" :disabled="busy || readingRebind" @settled="rebindSettled" />
    </section>
    <dl class="review-values detail-progress" aria-label="当前办理摘要">
      <div><dt>当前审批阶段</dt><dd>{{ currentGateTitle }}</dd></div>
      <div><dt>等待原因</dt><dd>{{ waitingReason(selected.waiting_reason) }}</dd></div>
    </dl>
    <div class="detail-layout">
      <section class="panel detail">
        <h2>申请内容</h2>
        <BusinessSummary v-if="selected.business" :business="selected.business" :manual-closure="selected.manual_closure" />
        <ProcurementOutcome v-else-if="selected.manual_closure || hasSeatProjection" :result="delivery" :manual-closure="selected.manual_closure" />
        <dl
          v-else-if="lifecycle"
          class="review-values"
          aria-label="人员变动执行依据"
        >
          <div>
            <dt>办理类型</dt>
            <dd>{{ requestTitle(selected) }}</dd>
          </div>
          <div>
            <dt>目标人员</dt>
            <dd>{{ lifecycle.subject_id }}</dd>
          </div>
          <div>
            <dt>生效时间</dt>
            <dd>{{ fmt(lifecycle.effective_at) }}</dd>
          </div>
          <template v-if="roleTemplates.length === 2">
            <div>
              <dt>源部门 / 岗位</dt>
              <dd>
                {{ roleTemplates[0].department_id }} /
                {{ roleTemplates[0].job_role }}
              </dd>
            </div>
            <div>
              <dt>目标部门 / 岗位</dt>
              <dd>
                {{ roleTemplates[1].department_id }} /
                {{ roleTemplates[1].job_role }}
              </dd>
            </div>
            <div>
              <dt>新增授权截止</dt>
              <dd>
                {{
                  fmt(lifecycle.role_change_templates.authorization_valid_until)
                }}
              </dd>
            </div>
          </template>
          <div v-if="lifecycle.undo_request_id">
            <dt>原执行申请</dt>
            <dd>{{ lifecycle.undo_request_id }}</dd>
          </div>
        </dl>
        <dl v-else-if="selected.snapshot?.procurement" class="review-values">
          <div><dt>商品与用途</dt><dd>{{ selected.snapshot.procurement.purpose || '历史用途缺失' }}</dd></div>
          <div><dt>申请使用人</dt><dd>{{ selected.snapshot.procurement.assignee_ids?.join('、') || '本次未指定使用人' }}</dd></div>
        </dl>
        <dl v-else-if="facts.employees?.length" class="review-values">
          <div>
            <dt>岗位 / 团队</dt>
            <dd>{{ facts.role || "未提供" }}</dd>
          </div>
          <div>
            <dt>办理人数</dt>
            <dd>{{ facts.employees?.length ?? 0 }} 人</dd>
          </div>
          <div>
            <dt>入职日期</dt>
            <dd>{{ facts.start_date || "未提供" }}</dd>
          </div>
          <div>
            <dt>权限截止</dt>
            <dd>{{ facts.end_date || "未提供" }}</dd>
          </div>
          <div>
            <dt>代码仓库</dt>
            <dd>{{ facts.repo_id || "未提供" }}</dd>
          </div>
          <div>
            <dt>仓库权限</dt>
            <dd>{{ permissionNames[facts.permission] || "未提供" }}</dd>
          </div>
          <div>
            <dt>邮箱域</dt>
            <dd>{{ facts.email_domain || "未提供" }}</dd>
          </div>
          <div>
            <dt>工单项目</dt>
            <dd>{{ facts.project_id || "未提供" }}</dd>
          </div>
          <div v-if="facts.paid_item">
            <dt>席位与预计总费用</dt>
            <dd>
              {{ facts.paid_item }} · ¥{{
                (
                  ((facts.unit_price_cents ?? 0) *
                    (facts.employees?.length ?? 0)) /
                  100
                ).toFixed(2)
              }}
            </dd>
          </div>
        </dl>
        <p v-else-if="!selected.business">历史业务类型或资料缺失，需要核实原批准版本。</p>
        <section
          v-if="onboarding"
          class="review-block"
          aria-label="入职人事与授权依据"
        >
          <h3>入职人事与授权依据</h3>
          <p>
            申请人 {{ selected.requester }} · 目标部门
            {{ onboarding.department_id }} · 岗位 {{ onboarding.job_role }} ·
            岗位模板 v{{ onboarding.template_version }}
          </p>
          <p>授权策略版本：{{ onboarding.policy_version || "未记录" }}</p>
          <p v-if="onboarding.continuation" aria-label="已保留入职效果">
            本次为原申请的补正版本。已按原收据保留
            {{ onboarding.continuation.retained.length }} 项办理结果，
            原账号和邮箱不重复创建；下方计划仅包含本次待批准的剩余动作。
          </p>
          <ul class="employee-summary">
            <li
              v-for="(record, index) in onboarding.hr_records"
              :key="record.person_id"
            >
              {{ facts.employees?.[index]?.name || record.person_id }}
              <span class="muted">{{
                facts.employees?.[index]?.username || ""
              }}</span>
              · HR 记录 v{{ record.version }} ·
              {{ record.confirmed_by || "确认人未记录" }} 于
              {{ fmt(record.confirmed_at) }} 确认
              <span
                v-if="record.employment_start || record.employment_end"
                class="muted"
              >
                · 人事日期 {{ record.employment_start || "—" }} 至
                {{ record.employment_end || "—" }}
              </span>
            </li>
          </ul>
          <dl class="review-values">
            <div>
              <dt>计划生效（Asia/Shanghai）</dt>
              <dd>{{ fmt(onboarding.effective_at) }}</dd>
            </div>
            <div>
              <dt>临时权限到期（Asia/Shanghai）</dt>
              <dd>{{ fmt(onboarding.access_expires_at) }}</dd>
            </div>
          </dl>
          <p
            v-if="onboardingNotEffective"
            class="message caution"
            role="status"
          >
            尚未到计划生效时间。审批可以按关口完成，后台会等到该时间后再执行获准步骤。
          </p>
          <p v-else class="muted">
            HR 记录和岗位模板版本在预览时冻结；后台执行前还会核验当前版本。
          </p>
        </section>
        <details v-if="facts.employees?.length">
          <summary>
            查看员工名单（{{ facts.employees.length }} 人，部分信息已脱敏）
          </summary>
          <ul class="employee-summary">
            <li v-for="(employee, i) in facts.employees" :key="i">
              {{ employee.name || "员工 " + (Number(i) + 1) }}
              <span class="muted">{{ employee.username }}</span>
            </li>
          </ul>
        </details>
        <h3>
          {{
            selected.status === "succeeded"
              ? "本次办理的批准范围"
              : "本次办理将产生的影响"
          }}
        </h3>
        <div class="operation-grid">
          <div v-for="[name, count] in operationGroups" :key="name">
            <UiIcon name="check" :size="17" /><span>{{ name }}</span
            ><strong>{{ count }} 项</strong>
          </div>
        </div>
        <details
          v-if="selected.snapshot?.plan?.warnings?.length"
          aria-label="提交时预演记录"
        >
          <summary>提交时预演记录（历史说明，不代表当前办理结果）</summary>
          <ul class="warnings">
            <li
              v-for="warning in selected.snapshot.plan.warnings"
              :key="warning"
            >
              {{ warning }}
            </li>
          </ul>
        </details>
        <section
          v-if="selected.workflow_version === 2"
          class="decision stage-gates"
        >
          <h3>阶段审批 · {{ selected.business?.approval.semantics || gateName(selected.current_gate) }}</h3>


          <p>
            当前情况：{{ waitingReason(selected.waiting_reason)
            }}<template v-if="selected.current_gate">
              · 候选审批人（尚未指派）：{{
                selected.candidate_ids?.join("、") || "待指派或已处理"
              }}</template
            >
          </p>
          <ol>
            <li v-for="gate in selected.gates" :key="gate.gate_id">
              <strong>{{ gateTitle(gate) }}</strong>
              <p>
                {{ labels[gate.status] || gate.status }} ·
                {{ requiredCapabilities(gate) }} · 有效至
                {{ fmt(gate.contract?.expires_at) }}
              </p>
              <p v-if="gate.decision">
                {{ gate.decision.actor }} ·
                {{ gate.decision.decision === "approve" ? "已批准" : "已拒绝" }}
                · {{ gate.decision.reason }}
              </p>
            </li>
          </ol>
          <p>
            预演中的待资源核验仍需正式执行检查，关口批准不表示这些核验已通过。
          </p>
          <form
            v-if="
              !procurementClosed && selected.requester === identity.id &&
              ![
                'succeeded',
                'rejected',
                'cancelled',
                'expired',
                'blocked',
              ].includes(selected.status)
            "
            @submit.prevent="emit('cancel', cancellationReason.trim())"
          >
            <label
              >取消原因<input
                v-model="cancellationReason"
                required
                maxlength="500"
            /></label>
            <button
              class="danger"
              :disabled="busy || !cancellationReason.trim()"
            >
              取消后续办理
            </button>
          </form>
          <StageTimeline
            v-if="!eventAccessDenied"
            :selected="selected"
            :api="api"
          />
          <p v-else role="alert">
            当前身份无法读取此申请的业务事件，请核对授权。
          </p>
        </section>

        <section
          v-if="
            selected.status === 'approved_ready' ||
            selected.workflow_version === 2
          "
          class="decision"
        >
          <h3>办理进度</h3>
          <p v-if="selected.workflow_version !== 2">
            执行会修改业务数据。失败后按已批准的补偿分组撤销本组已完成操作，组外工作保留。结果未知或数据已被修改时转人工核对。
          </p>
          <p v-if="!selected.executable && selected.workflow_version !== 2">
            此历史审批没有可恢复的执行参数，请重新预演并提交。
          </p>
          <BackgroundPanel
            v-if="!procurementClosed"
            :key="'background-' + selected.id"
            :request-id="selected.id"
            :execution-status="selected.execution?.status"
            :business-status="selected.status"
            :api="api"
            @changed="refreshProgress"
            @state="backgroundState = $event"
          />
          <button
            v-if="
              selected.executable &&
              identity.can_execute &&
              !reconciliationClosed && !procurementClosed &&
              !['queued', 'running', 'waiting', 'completed'].includes(
                backgroundState,
              ) &&
              (!selected.execution ||
                [
                  'running',
                  'retry_waiting',
                  'compensating',
                  'compensation_waiting',
                ].includes(selected.execution.status))
            "
            :disabled="busy"
            @click="execute"
          >
            {{
              backgroundState === "blocked"
                ? "重新授权并继续"
                : selected.execution
                  ? "继续办理"
                  : "开始办理"
            }}
          </button>
          <template v-if="selected.execution">
            <p v-if="selected.related_rollbacks?.length" class="muted">
              以下保留正向办理的原始记录；独立回滚的已确认结果单独列出，不改写原办理结果。
            </p>
            <p role="status">
              {{
                labels[selected.execution.status] ?? selected.execution.status
              }}
            </p>
            <div class="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th>步骤</th>
                    <th>结果</th>
                    <th>调用次数</th>
                    <th>失败原因</th>
                  </tr>
                </thead>
                <tbody>
                  <tr
                    v-for="step in selected.execution.steps"
                    :key="step.step_id"
                  >
                    <td>{{ stepName(step.step_id) }}</td>
                    <td>
                      {{
                        step.status === "partial_success"
                          ? "批次部分成功"
                          : (labels[step.status] ?? step.status)
                      }}
                    </td>
                    <td>{{ step.attempts }}</td>
                    <td>{{ step.code ?? "—" }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
            <details>
              <summary>重试与执行记录</summary>
              <pre>{{ JSON.stringify(selected.execution, null, 2) }}</pre>
            </details>
            <template v-if="selected.execution.summary">
              <h3>最终影响范围</h3>
              <p v-if="selected.related_rollbacks?.length" class="muted">
                此处是正向办理结束时的范围，后续处置请见“独立回滚结果”。
              </p>
              <p>
                原始执行未全部成功：{{
                  selected.execution.summary.failed?.join("、") || "无"
                }}
              </p>
              <p>
                尚未确认撤销的成功步骤：{{
                  selected.execution.summary.retained?.join("、") || "无"
                }}
              </p>
              <p>
                已补偿：{{
                  selected.execution.summary.compensated?.join("、") || "无"
                }}
              </p>
              <p>
                未执行：{{
                  selected.execution.summary.not_started?.join("、") || "无"
                }}
              </p>
              <p>
                结果未知：{{
                  selected.execution.summary.unknown?.join("、") || "无"
                }}
              </p>
              <p>
                补偿结果未知：{{
                  selected.execution.summary.compensation_unknown?.join("、") ||
                  "无"
                }}
              </p>
              <p>
                需人工处理：{{
                  selected.execution.summary.manual?.join("、") || "无"
                }}
              </p>
            </template>
            <section
              v-if="selected.related_rollbacks?.length"
              class="review-block"
              aria-label="独立回滚结果"
            >
              <h3>独立回滚结果</h3>
              <p>
                回滚通过独立批准执行；这里只展示供应方收据已确认的处置，原申请的失败与成功记录继续保留。
              </p>
              <article
                v-for="(rollback, index) in selected.related_rollbacks"
                :key="rollback.request_id || `prepared-${index}`"
              >
                <h4>
                  {{
                    rollback.status === "succeeded"
                      ? "回滚已完成"
                      : `回滚状态：${labels[rollback.status] || rollback.status}`
                  }}
                </h4>
                <p v-if="rollback.request_id">
                  独立回滚申请：<code>{{ rollback.request_id }}</code>
                </p>
                <p v-else>尚未提交独立回滚申请。</p>
                <ul v-if="rollback.confirmed_steps.length">
                  <li
                    v-for="effect in rollback.confirmed_steps"
                    :key="effect.receipt_key"
                  >
                    {{ operationName(effect.operation) }} ·
                    {{ labels[effect.status] || effect.status }} · 正式收据
                    <code>{{ effect.receipt_key }}</code>
                  </li>
                </ul>
                <p v-else>尚无已确认的回滚效果，请继续核对实际结果。</p>
              </article>
            </section>
            <template
              v-for="step in selected.execution.steps"
              :key="'items-' + step.step_id"
            >
              <div v-if="step.items" class="table-wrap">
                <h3>批次逐项结果 · {{ stepName(step.step_id) }}</h3>
                <p>这里展示原始执行结果，补偿后的状态见“最终影响范围”。</p>
                <table>
                  <thead>
                    <tr>
                      <th>工单 ID</th>
                      <th>原始结果</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr v-for="item in step.items" :key="item.id">
                      <td>{{ item.id }}</td>
                      <td>
                        {{
                          item.status === "assigned" ? "分配成功" : "分配失败"
                        }}
                      </td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </template>
            <template v-if="selected.execution.saga">
              <h3>补偿记录</h3>
              <p>
                分组：{{ selected.execution.saga.group || "无" }} ·
                {{ selected.execution.saga.status }}
              </p>
              <div class="table-wrap">
                <table>
                  <thead>
                    <tr>
                      <th>原步骤</th>
                      <th>补偿结果</th>
                      <th>次数</th>
                      <th>原因</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr
                      v-for="undo in selected.execution.saga.steps"
                      :key="undo.step_id"
                    >
                      <td>{{ stepName(undo.step_id) }}</td>
                      <td>
                        {{
                          undo.status === "succeeded" ? "已补偿" : undo.status
                        }}
                      </td>
                      <td>{{ undo.attempts }}</td>
                      <td>{{ undo.code || "—" }}</td>
                    </tr>
                  </tbody>
                </table>
              </div>
              <p
                v-if="
                  selected.execution.status === 'compensation_failed' ||
                  selected.execution.saga.status === 'blocked_unknown_outcome'
                "
              >
                请核对供应方操作记录和实际资源状态。不要创建新申请重复执行；自动重试预算不会因刷新而重置。
              </p>
            </template>
          </template>
          <ReconciliationPanel
            v-if="selected.execution && !procurementClosed"
            :key="'reconciliation-' + selected.id"
            :request-id="selected.id"
            :execution-status="selected.execution.status"
            :can-reconcile="identity.can_reconcile"
            :can-resolve="identity.can_resolve"
            :api="api"
            @state="reconciliationClosed = $event === 'closed'"
            @closed="
              reconciliationClosed = true;
              refreshProgress();
            "
          />
        </section>
    <section class="panel flow-overview" aria-label="流程概览">
      <h2>现在走到哪里</h2>
      <dl class="review-values">
        <div>
          <dt>当前关口</dt>
          <dd>{{ currentGateTitle }}</dd>
        </div>
        <div>
          <dt>等待原因</dt>
          <dd>{{ waitingReason(selected.waiting_reason) }}</dd>
        </div>
        <div>
          <dt>当前候选审批人（尚未指派）</dt>
          <dd>{{ currentOwner }}</dd>
        </div>
        <div>
          <dt>审批有效至</dt>
          <dd>{{ fmt(selected.expires_at) }}</dd>
        </div>
      </dl>
      <ol v-if="flowNodes.gates.length" class="gate-rail" aria-label="审批关口">
        <li
          v-for="gate in flowNodes.gates"
          :key="gate.id"
          :class="[
            'gate-node',
            gate.status === 'completed' || gate.status === 'approved'
              ? 'done'
              : selected.current_gate === gate.id
                ? 'current'
                : gate.status,
          ]"
        >
          <strong>{{ gate.title }}</strong>
          <small>
            {{
              gate.status === "approve"
                ? "已批准"
                : gate.status === "reject"
                  ? "已拒绝"
                  : (labels[gate.status] ?? gate.status)
            }}
            <template v-if="gate.actor"> · {{ gate.actor }}</template>
          </small>
        </li>
      </ol>
      <details v-if="flowNodes.steps.length" class="flow-dag">
        <summary>办理步骤依赖图 · {{ flowNodes.steps.length }} 步</summary>
        <PlanDag
          :steps="flowNodes.steps"
          :preview="selected.snapshot?.preview"
        />
        <ul class="step-results">
          <li v-for="step in flowNodes.steps" :key="step.id">
            {{ operationName(step.operation) }} ·
            {{ stepLabel(step.result) }}
            <span v-if="step.attempts" class="muted"
              >· 调用 {{ step.attempts }} 次</span
            >
          </li>
        </ul>
      </details>
    </section>
        <details class="technical-records">
          <summary>查看操作明细、预演与制度依据</summary>
          <details
            v-if="selected.snapshot?.memory_context"
            class="memory-provenance"
          >
            <summary>本次使用的记忆来源（提交时冻结）</summary>
            <p>{{ selected.snapshot.memory_context.notice }}</p>
            <ul>
              <li
                v-for="source in selected.snapshot.memory_context.sources"
                :key="source.field"
              >
                {{ source.field }} ← {{ memorySources[source.source] }}
              </li>
            </ul>
            <p v-if="selected.snapshot.memory_context.organization">
              组织版本
              {{ selected.snapshot.memory_context.organization.version }} ·
              建议导师
              {{
                selected.snapshot.memory_context.organization.mentor_id ??
                "未设置"
              }}
            </p>
          </details>
          <h3>计划与回滚限制</h3>
          <div class="table-wrap">
            <table class="plan-table">
              <thead>
                <tr>
                  <th>步骤 / 操作</th>
                  <th>依赖</th>
                  <th>风险</th>
                  <th>回滚限制</th>
                  <th>补偿分组</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="step in steps" :key="step.id">
                  <td>
                    <strong>{{ step.id }}</strong
                    ><small>{{ operationName(step.operation) }}</small>
                  </td>
                  <td>{{ step.depends_on.join(", ") || "起点" }}</td>
                  <td>
                    <span class="risk" :class="step.risk">{{
                      risks[step.risk]
                    }}</span>
                  </td>
                  <td>{{ step.rollback }}</td>
                  <td>{{ step.saga_group || "未启用自动补偿" }}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <h3>预演影响</h3>
          <section
            v-if="selected.business_changes?.length"
            aria-label="业务前后变化"
          >
            <p>每项变化注明预演或原收据确认；预演不代表已经执行。</p>
            <ul>
              <li
                v-for="(change, index) in selected.business_changes"
                :key="index"
              >
                {{
                  change.basis === "receipt" ? "原收据已确认" : "批准版本预演"
                }}
                · {{ stepName(change.step_id) }} · {{ change.label }}：
                {{ change.before }} → {{ change.after }} （{{
                  change.basis === "receipt"
                    ? "已发生"
                    : previewStatusLabels[change.status] || "预演结果待核验"
                }}）
              </li>
            </ul>
          </section>
          <details v-for="row in diffRows" :key="row.step_id">
            <summary>
              {{ row.step_id }} ·
              {{ previewStatusLabels[row.status] ?? row.status }}
            </summary>
            <p
              v-for="(change, index) in Array.isArray(row.diff) ? row.diff : []"
              :key="index"
            >
              {{ change.collection || "资源" }} ·
              {{ change.id || row.step_id }}：
              {{
                change.before == null
                  ? "新增"
                  : change.after == null
                    ? "移除"
                    : "更新已授权字段"
              }}
            </p>
            <pre v-if="capabilities.can_read_trace">{{
              JSON.stringify(row.diff ?? row, null, 2)
            }}</pre>
          </details>
          <details>
            <summary>制度依据与授权记录</summary>
            <EvidenceExcerpt
              v-if="selected.snapshot?.evidence?.length"
              :evidence="selected.snapshot.evidence"
            />
            <pre v-if="capabilities.can_read_trace">{{
              JSON.stringify(selected.snapshot?.decisions, null, 2)
            }}</pre>
          </details>
          <p class="muted">
            审批快照版本：<code>{{ selected.plan_hash }}</code>
          </p>
          <details @toggle="loadAudit">
            <summary>审计链 · 谁在什么时候做了什么</summary>
            <p class="muted">
              每条记录用链式哈希绑定前一条，任何一条被改动都会导致校验失败。
            </p>
            <p v-if="audit.error" class="message error" role="alert">
              {{ audit.error }}
            </p>
            <ol class="audit-list">
              <li v-for="entry in audit.items ?? []" :key="entry.id">
                <strong>{{ auditLabels[entry.action] ?? entry.action }}</strong>
                <span class="muted">
                  · {{ entry.actor }} · {{ fmt(entry.created_at) }}</span
                >
                <code>{{ entry.entry_hash.slice(0, 12) }}</code>
              </li>
            </ol>
            <p v-if="audit.items?.length === 0" class="muted">暂无审计记录。</p>
            <template v-if="identity.role === 'admin'">
              <button class="quiet" :disabled="busy" @click="verifyAudit">
                校验整条审计链
              </button>
              <p
                v-if="auditVerify"
                :class="['message', auditVerify.valid ? '' : 'error']"
                role="status"
              >
                {{
                  auditVerify.valid
                    ? `链完整：已校验 ${auditVerify.checked} 条。`
                    : `校验失败（${auditVerify.reason}）：第 ${auditVerify.broken_at ?? "?"} 条起不一致。`
                }}
              </p>
            </template>
          </details>
        </details>
      </section>
      <aside class="detail-aside">
        <ActionPanel title="当前审批动作"
          v-if="
            !procurementClosed && (selected.workflow_version !== 2 ||
            ['awaiting_approval', 'pending_assignment'].includes(
              selected.status,
            ))
          "
          class="decision"
        >
          <div class="approval-card" aria-label="本次批准内容">
            <p>
              <strong>本次批准内容</strong>
              <span>{{ approvalScope }}</span>
            </p>
            <dl v-if="approvalFacts.length" class="review-values">
              <div v-for="fact in approvalFacts" :key="fact.label">
                <dt>{{ fact.label }}</dt>
                <dd>{{ fact.value }}</dd>
              </div>
            </dl>
            <p>
              <strong>版本</strong>
              <span
                >计划 {{ selected.plan_hash.slice(0, 12) }} ·
                {{
                  selected.gates
                    ?.find((g) => g.gate_id === selected.current_gate)
                    ?.contract_digest?.slice(0, 12) ||
                  "关口契约未记录"
                }}</span
              >
            </p>
            <p v-if="policyBasis">
              <strong>制度与风险依据</strong><span>{{ policyBasis }}</span>
            </p>
          </div>
          <template v-if="selected.decision"
            ><p>
              <strong>{{ selected.decision.actor }}</strong> 于
              {{ fmt(selected.decision.decided_at) }}
              {{ selected.decision.decision === "approve" ? "批准" : "拒绝" }}
            </p>
            <p>{{ selected.decision.reason || "未填写附加说明" }}</p>
            <p>{{ selected.report }}</p></template
          ><template v-else-if="stageCanDecide"
            ><label
              >审批说明（拒绝时必填，会原样展示给申请人）<textarea
                v-model="reason"
                maxlength="1000"
                rows="3"
                placeholder="请说明需要补充或修改的内容，不要填写员工敏感信息。"
              ></textarea>
            </label>
            <div class="actions">
              <button :disabled="busy" @click="decide('approve')">
                {{ selected.business?.approval.semantics || '批准计划' }}</button
              ><button
                class="danger"
                :disabled="busy || !reason.trim()"
                @click="decide('reject')"
              >
                拒绝并记录理由
              </button>
            </div>
            <p class="muted">
              拒绝会结束本次申请。需要补资料时请使用“退回补充资料”，系统保留原申请关联并要求重新确认、重新审批。
            </p></template
          >
          <p v-else class="muted">
            {{
              selected.expired
                ? "申请已过期，请重新预演并提交。"
                : selected.requester === identity.id
                  ? "你是申请人，需要另一位有权限的审批人作出决定。"
                  : selected.routing_status === "pending_assignment"
                    ? "当前部门还没有合格审批人，申请处于待指派状态。"
                    : "当前身份无审批权限，或该申请不在你的部门范围内。"
            }}
          </p>
          <button
            v-if="selected.recovery_needed"
            class="quiet"
            :disabled="busy"
            @click="recover"
          >
            从已保存进度恢复
          </button>
        </ActionPanel>
        <Card title="审批前请核对">
          <ul class="checklist">
            <li v-for="item in selected.business?.checklist || ['核对业务对象与本关批准范围', '核对原批准版本及办理限制']" :key="item">{{ item }}</li>
          </ul>
          <p class="risk-note">
            {{ steps.length }} 项操作 ·
            {{ steps.filter((s: any) => s.risk === "high").length }} 项高风险
          </p>
        </Card>
        <section class="panel">
          <h3>办理规则</h3>
          <p>
            {{
              selected.workflow_version === 2
                ? "每关批准后，服务端自动办理本阶段。异常、拒绝或取消时停止后续步骤，已发生效果保留。"
                : "审批通过后才可以开始办理。发生异常时，先查看结果和处理提示。"
            }}
          </p>
          <p>请勿重复创建申请，以免重复开通资源。</p>
        </section>
      </aside>
    </div>
  </article>
</template>
