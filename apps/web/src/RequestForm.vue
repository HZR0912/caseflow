<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from "vue";
import PlanPreview from "./PlanPreview.vue";
import UiIcon from "./UiIcon.vue";
import { ApiError } from "./session";
import {
  fmt,
  localToday,
  type OnboardingPersonnel,
  type PlanningInput,
} from "./workflow";

const props = defineProps<{
  busy: boolean;
  questions: string[];
  api: (path: string, init?: RequestInit) => Promise<any>;
  memorySelection?: Record<string, unknown>;
  correctionId?: string;
  correctionSourceId?: string;
  recoveryPending?: boolean;
}>();
const emit = defineEmits<{
  submit: [value: PlanningInput, rejectConfirmation: (code: string) => void];
  retry: [];
  cancel: [];
}>();
const step = ref(1);
const personnel = ref<OnboardingPersonnel[]>([]);
const requesterId = ref("");
const selectedIds = ref<string[]>([]);
const description = ref("");
const loading = ref(false);
const loadError = ref("");
const error = ref("");
const plan = ref<any>();
const confirmedInput = ref<PlanningInput>();
const previewBusy = ref(false);
const planFingerprint = ref("");
const automatic = ref(false);
const purchaseEnabled = ref(false),
  purchaseItems = ref<any[]>([]),
  purchaseIds = ref<string[]>([]),
  purchaseQuotes = ref<any[]>([]);
const purchasePurpose = ref("");
const exceptionReason = ref("");
const exceptionRequired = ref(false);
const exceptionCode = "procurement_lead_exception_explanation_required";
const demandRequestId = ref("");
const retainedPurchase = ref<any>();
const sourceDemand = ref<any>();
const retainedItems = computed(
  () =>
    new Set<string>(
      (retainedPurchase.value?.orders ?? []).map((order: any) => order.item_id),
    ),
);
async function loadPurchasing() {
  const current = generation;
  purchaseQuotes.value = [];
  if (!purchaseEnabled.value) return;
  try {
    const result = await props.api("/v1/procurement/catalog");
    if (current === generation && purchaseEnabled.value)
      purchaseItems.value = result.items;
  } catch (e) {
    if (current !== generation) return;
    error.value = e instanceof Error ? e.message : "采购目录读取失败";
  }
}
async function quotePurchasing() {
  const current = generation;
  const ids = [...purchaseIds.value];
  try {
    purchaseQuotes.value = [];
    const quotes = [];
    for (const item_id of ids) {
      if (retainedItems.value.has(item_id)) {
        quotes.push({
          item_id,
          name:
            purchaseItems.value.find((i) => i.item_id === item_id)?.name ??
            item_id,
          total_cents: 0,
          retained: true,
        });
        continue;
      }
      const quote = await props.api("/v1/procurement/quote", {
        method: "POST",
        body: JSON.stringify({ item_id, quantity: 1 }),
      });
      if (
        current !== generation ||
        !purchaseEnabled.value ||
        JSON.stringify(ids) !== JSON.stringify(purchaseIds.value)
      )
        return;
      quotes.push(quote);
    }
    purchaseQuotes.value = quotes;
  } catch (e) {
    if (current !== generation) return;
    error.value = e instanceof Error ? e.message : "采购报价失败";
  }
}

const selectedPeople = computed(() =>
  selectedIds.value
    .map((id) => personnel.value.find((person) => person.person_id === id))
    .filter((person): person is OnboardingPersonnel => Boolean(person)),
);
const selectionFingerprint = computed(() =>
  JSON.stringify({
    correctionId: props.correctionId,
    ids: selectedIds.value,
    description: description.value,
    memory: props.memorySelection ?? {},
    purchase: !purchaseEnabled.value
      ? null
      : demandRequestId.value.trim()
        ? [demandRequestId.value.trim()]
        : [purchaseIds.value, purchaseQuotes.value, purchasePurpose.value, exceptionReason.value.trim()],
  }),
);
const planStale = computed(
  () =>
    Boolean(plan.value) && planFingerprint.value !== selectionFingerprint.value,
);
const hasCurrentPlan = computed(
  () => plan.value?.status === "awaiting_approval" && !planStale.value,
);
const onboarding = computed(() => plan.value?.onboarding_p5);
const canConfirm = computed(
  () =>
    hasCurrentPlan.value &&
    Boolean(plan.value?.confirmation_digest) &&
    Boolean(plan.value?.auto_confirmation) &&
    automatic.value,
);

function sameTemplate(person: OnboardingPersonnel) {
  return (
    person.status === "confirmed" &&
    Boolean(person.template_version) &&
    Boolean(person.repo_id && person.project_id && person.email_domain)
  );
}

async function loadDirectory() {
  const current = generation;
  loading.value = true;
  loadError.value = "";
  try {
    const [directory, identity] = await Promise.all([
      props.api("/v1/onboarding/personnel"),
      props.api("/v1/approval-requests/identity"),
    ]);
    if (current !== generation) return;
    personnel.value = directory.items ?? [];
    requesterId.value = identity.id ?? "";
    if (props.correctionSourceId) {
      const source = await props.api(
        `/v1/approval-requests/${props.correctionSourceId}`,
      );
      if (current !== generation) return;
      selectedIds.value = (
        source.snapshot?.onboarding_p5?.hr_records ?? []
      ).map((r: any) => r.person_id);
      const purchase = source.snapshot?.procurement;
      if (purchase) {
        if (source.revision_scope?.available === false)
          throw new Error(
            "原采购效果尚待核对，请联系详情中的可联系处理人，按原执行记录完成核对后重试。",
          );
        retainedPurchase.value = source.revision_scope;
        sourceDemand.value = purchase.source_demand;
        purchaseEnabled.value = true;
        exceptionReason.value = purchase.exception_reason ?? "";
        purchasePurpose.value = purchase.purpose;
        demandRequestId.value = purchase.source_demand?.request_id ?? "";
        purchaseIds.value = [
          ...new Set<string>([
            ...(purchase.quotes ?? []).map((q: any) => q.item_id),
            ...(purchase.reused_licenses ?? []).map((q: any) => q.item_id),
            ...retainedItems.value,
          ]),
        ];
        await loadPurchasing();
      }
    }
  } catch (e) {
    if (current !== generation) return;
    loadError.value =
      e instanceof Error ? e.message : "无法读取当前范围内的人事记录";
  } finally {
    if (current === generation) loading.value = false;
  }
}

onMounted(() => void loadDirectory());
watch(
  () => props.correctionSourceId,
  () => {
    generation++;
    plan.value = undefined;
    confirmedInput.value = undefined;
    automatic.value = false;
    purchaseEnabled.value = false;
    purchaseQuotes.value = [];
    exceptionReason.value = "";
    exceptionRequired.value = false;
    previewBusy.value = false;
    retainedPurchase.value = undefined;
    sourceDemand.value = undefined;
    demandRequestId.value = "";
    void loadDirectory();
  },
);

function togglePerson(person: OnboardingPersonnel, checked: boolean) {
  error.value = "";
  if (checked) {
    if (!sameTemplate(person)) {
      error.value = "请选择已确认且具有有效岗位模板的人事记录。";
      return;
    }
    selectedIds.value = [person.person_id];
  } else {
    selectedIds.value = selectedIds.value.filter(
      (id) => id !== person.person_id,
    );
  }
  plan.value = undefined;
  confirmedInput.value = undefined;
  planFingerprint.value = "";
  automatic.value = false;
}

function makeInput(): PlanningInput {
  if (
    purchaseEnabled.value &&
    !demandRequestId.value.trim() &&
    (!purchasePurpose.value ||
      !purchaseIds.value.length ||
      purchaseQuotes.value.length !== purchaseIds.value.length ||
      purchaseQuotes.value.some((q) => !purchaseIds.value.includes(q.item_id)))
  )
    throw new Error("请填写采购用途并取得本份入职完整工具需求的可信报价");
  if (purchaseEnabled.value && !demandRequestId.value.trim() && exceptionRequired.value && !exceptionReason.value.trim())
    throw new Error("请填写采购例外说明后重新预览。");
  return {
    text: `请按已确认的人事记录和岗位模板为 ${selectedPeople.value.length} 位员工办理入职。${description.value.trim()}`,
    today: localToday(),
    facts: {},
    target_person_ids: [...selectedIds.value],
    memory: { ...props.memorySelection },
    ...(purchaseEnabled.value
      ? {
          procurement: demandRequestId.value.trim()
            ? { demand_request_id: demandRequestId.value.trim() }
            : {
                purpose: purchasePurpose.value,
                ...(exceptionReason.value.trim() ? { exception_reason: exceptionReason.value.trim() } : {}),
                expected_total_cents: purchaseQuotes.value.reduce(
                  (sum, q) => sum + q.total_cents,
                  0,
                ),
                lines: purchaseQuotes.value.map((q) => ({
                  item_id: q.item_id,
                  quantity: 1,
                  quote: q.quote,
                })),
              },
        }
      : {}),
  };
}

async function previewPlan() {
  const current = generation;
  if (previewBusy.value) return;
  error.value = "";
  if (!selectedIds.value.length) {
    error.value = "请先选择当前范围内已确认的人事记录。";
    return;
  }
  previewBusy.value = true;
  const requestedFingerprint = selectionFingerprint.value;
  try {
    const input = makeInput();
    confirmedInput.value = undefined;
    const result = await props.api("/v1/plans/preview", {
      method: "POST",
      headers: props.correctionId
        ? { "Correction-Id": props.correctionId }
        : {},
      body: JSON.stringify(input),
    });
    if (
      current !== generation ||
      selectionFingerprint.value !== requestedFingerprint
    )
      return;
    plan.value = result;
    planFingerprint.value = requestedFingerprint;
    confirmedInput.value = input;
    automatic.value = false;
    if (plan.value?.status !== "awaiting_approval") {
      error.value =
        plan.value?.questions?.join("；") ||
        "服务端未生成可提交计划，请核对人事记录和模板后重试。";
    }
    await nextTick();
  } catch (e) {
    if (current !== generation || selectionFingerprint.value !== requestedFingerprint) return;
    if (e instanceof ApiError && e.status === 409 && e.code === exceptionCode) {
      rejectConfirmation(exceptionCode);
      return;
    }
    clearConfirmation();
    error.value =
      e instanceof Error ? e.message : "服务端计划预览失败，请重试。";
  } finally {
    if (current === generation) previewBusy.value = false;
  }
}

let generation = 0;
onUnmounted(() => {
  generation++;
});

function clearConfirmation() {
  plan.value = undefined;
  confirmedInput.value = undefined;
  planFingerprint.value = "";
  automatic.value = false;
}

function rejectConfirmation(code: string) {
  clearConfirmation();
  if (code === exceptionCode) {
    exceptionRequired.value = true;
    step.value = 2;
    error.value = "请核对采购例外说明，再生成计划并重新确认。";
  } else {
    step.value = 3;
    error.value = "原计划已变更或过期，请重新生成并确认服务端计划。";
  }
}

async function advance() {
  const current = generation;
  if (props.busy || props.recoveryPending || loading.value || previewBusy.value) return;
  error.value = "";
  if (step.value === 1) {
    if (!selectedIds.value.length) {
      error.value = "请选择要办理的可信人事记录。";
      return;
    }
    step.value = 2;
  } else if (step.value === 2) {
    if (!selectedPeople.value.length) {
      step.value = 1;
      error.value = "所选人员已不在当前可见范围，请重新选择。";
      return;
    }
    step.value = 3;
  } else if (
    !plan.value ||
    planStale.value ||
    plan.value.status !== "awaiting_approval"
  ) {
    await previewPlan();
  } else {
    if (!canConfirm.value || !confirmedInput.value) {
      error.value = "请确认服务端计划及自动办理方式后再提交审批。";
      return;
    }
    emit("submit", {
      ...confirmedInput.value,
      auto_execute: true,
      confirmed_plan_digest: plan.value.confirmation_digest,
      auto_confirmation: plan.value.auto_confirmation,
    }, (code) => {
      if (current === generation) rejectConfirmation(code);
    });
  }
}

watch(
  () => props.questions,
  async (questions) => {
    if (questions.length) {
      error.value = questions.join("；");
      step.value = 3;
      plan.value = undefined;
      await nextTick();
    }
  },
);
</script>

<template>
  <section class="request-form">
    <div class="page-heading">
      <div>
        <p class="eyebrow">发起办事申请</p>
        <h1>员工入职办理</h1>
        <p class="muted">
          选择已确认的人事记录，核对岗位模板与服务端计划后提交。
        </p>
      </div>
      <span class="badge neutral">
        <UiIcon name="shield" :size="15" /> 审批后后台自动办理
      </span>
    </div>
    <ol class="form-stepper" aria-label="申请步骤">
      <li
        v-for="(title, index) in ['选择人员', '核对 HR 与模板', '计划确认']"
        :key="title"
        :class="{ current: step === index + 1, complete: step > index + 1 }"
        :aria-current="step === index + 1 ? 'step' : undefined"
      >
        <span>
          <UiIcon v-if="step > index + 1" name="check" :size="16" />
          <template v-else>{{ index + 1 }}</template>
        </span>
        {{ title }}
      </li>
    </ol>
    <div class="form-layout">
      <div v-if="recoveryPending" class="panel form-body">
        <p role="status">上次提交结果尚未确认。</p>
        <button type="button" :disabled="busy" @click="emit('retry')">按原确认重试提交</button>
      </div>
      <form v-show="!recoveryPending" class="panel form-body" novalidate @submit.prevent="advance">
        <p v-if="requesterId" class="muted">
          申请人：{{ requesterId }} · 申请部门与代办范围由服务端身份确定
        </p>
        <p v-if="loadError" class="message error" role="alert">
          {{ loadError }}
          <button type="button" class="text-button" @click="loadDirectory">
            重新读取
          </button>
        </p>
        <p v-if="error" class="message error" role="alert">{{ error }}</p>
        <section v-if="retainedPurchase" aria-label="原需求保留事实">
          <p v-if="sourceDemand">
            外部整单需求已付
            {{ sourceDemand.total_cents }}
            分；继续按原需求领取本人许可，不影响其他人员。关联需求：{{
              sourceDemand.request_id
            }}
          </p>
          <p>
            原需求已付 {{ retainedPurchase.paid_cents }} 分；保留
            {{ retainedPurchase.orders?.length ?? 0 }} 笔订单、
            {{ retainedPurchase.seats?.length ?? 0 }} 个已交付席位。
            本次重新核对剩余范围，主管及必要的独立财务审批仍须重新完成。
          </p>
        </section>
        <fieldset
          :disabled="busy || loading || previewBusy || Boolean(loadError)"
        >
          <template v-if="step === 1">
            <h2 class="form-step-title">选择要办理的人员</h2>
            <p class="muted">
              仅显示服务端按你的身份和部门范围授权的人事记录。姓名或账号文本不会创建新身份。
            </p>
            <p v-if="loading" role="status">正在读取授权范围内的人事记录…</p>
            <div v-else class="employee-list">
              <label
                v-for="person in personnel"
                :key="person.person_id"
                class="review-person personnel-option"
                :class="{ disabled: !sameTemplate(person) }"
              >
                <input
                  type="checkbox"
                  :value="person.person_id"
                  :checked="selectedIds.includes(person.person_id)"
                  :disabled="
                    !sameTemplate(person) &&
                    !selectedIds.includes(person.person_id)
                  "
                  @change="
                    togglePerson(
                      person,
                      ($event.target as HTMLInputElement).checked,
                    )
                  "
                />
                <span>
                  <strong>{{ person.display_name }}</strong>
                  <span>{{ person.username }} · {{ person.job_role }}</span>
                  <small>
                    部门 {{ person.department_id }} · HR {{ person.status }} ·
                    记录 v{{ person.version }} · 模板
                    {{
                      person.template_version
                        ? `v${person.template_version}`
                        : "待配置"
                    }}
                  </small>
                </span>
              </label>
              <p v-if="!personnel.length && !loading" class="list-empty">
                当前范围没有可见的人事记录。请由 HR 完成人事确认后再申请。
              </p>
            </div>
            <p class="muted">
              {{ selectedIds.length }}/1 人 · 每份申请仅办理一位可信目标人员
            </p>
          </template>
          <template v-else-if="step === 2">
            <h2 class="form-step-title">核对人事确认与岗位模板</h2>
            <p class="muted">
              下列信息来自服务端 HR
              记录与部门岗位模板。服务端预览时会再次核验版本。
            </p>
            <article
              v-for="person in selectedPeople"
              :key="person.person_id"
              class="review-block"
            >
              <h3>{{ person.display_name }} · {{ person.job_role }}</h3>
              <dl class="review-values">
                <div>
                  <dt>人事记录</dt>
                  <dd>
                    {{ person.person_id }} · v{{ person.version }} ·
                    {{ person.status }}
                  </dd>
                </div>
                <div>
                  <dt>部门</dt>
                  <dd>{{ person.department_id }}</dd>
                </div>
                <div>
                  <dt>HR 确认人</dt>
                  <dd>{{ person.confirmed_by || "未确认" }}</dd>
                </div>
                <div>
                  <dt>HR 确认时间</dt>
                  <dd>{{ fmt(person.confirmed_at) }}</dd>
                </div>
                <div>
                  <dt>雇佣日期</dt>
                  <dd>
                    {{ person.employment_start }} 至 {{ person.employment_end }}
                  </dd>
                </div>
                <div>
                  <dt>岗位模板</dt>
                  <dd>
                    {{
                      person.template_version
                        ? `v${person.template_version}`
                        : "待配置"
                    }}
                  </dd>
                </div>
                <div>
                  <dt>邮箱域</dt>
                  <dd>{{ person.email_domain || "待配置" }}</dd>
                </div>
                <div>
                  <dt>仓库 / 项目</dt>
                  <dd>
                    {{ person.repo_id || "待配置" }} /
                    {{ person.project_id || "待配置" }}
                  </dd>
                </div>
                <div>
                  <dt>模板权限</dt>
                  <dd>{{ person.permission || "待配置" }}</dd>
                </div>
              </dl>
            </article>
            <label
              ><input
                v-model="purchaseEnabled"
                type="checkbox"
                @change="loadPurchasing"
              />入职附带软件采购</label
            >
            <section v-if="purchaseEnabled" class="onboarding-purchase">
              <label
                >已批准整单入职采购申请编号（选填）<input
                  v-model="demandRequestId"
              /></label>
              <p>
                多人需求先在软件采购中按已确认人员聚合报价和批准。填写原申请编号后，只绑定原已购席位，审批仍核对整单金额。
              </p>
              <template v-if="!demandRequestId.trim()">
                <p>
                  本人员整份需求的所有商品合并审批，价格来自供应方。达到阈值先主管确认、再独立财务批准。
                </p>
                <label
                  >采购用途<input
                    v-model="purchasePurpose"
                    maxlength="500" /></label
                ><label>
                  采购例外说明{{ exceptionRequired ? '（必填）' : '（适用时填写）' }}
                  <textarea v-model="exceptionReason" maxlength="1000" />
                </label><label
                  >所需商品（每项一席）<select
                    v-model="purchaseIds"
                    multiple
                    @change="purchaseQuotes = []"
                  >
                    <option
                      v-for="item in purchaseItems"
                      :key="item.item_id"
                      :value="item.item_id"
                    >
                      {{ item.name }} · {{ item.vendor }}
                    </option>
                  </select></label
                ><button type="button" @click="quotePurchasing">
                  获取入职采购报价
                </button>
                <p v-for="q in purchaseQuotes" :key="q.item_id">
                  {{ q.name }} ·
                  <template v-if="q.retained"
                    >原付款收据保留，本次不重复支付</template
                  >
                  <template v-else
                    >{{ q.total_cents }} 分 · 有效至
                    {{ fmt(q.valid_until) }}</template
                  >
                </p>
                <p>
                  整份应付
                  {{
                    purchaseQuotes.reduce((sum, q) => sum + q.total_cents, 0)
                  }}
                  分
                </p>
              </template>
            </section>
            <label for="request-description"
              >补充说明（选填）
              <textarea
                id="request-description"
                v-model="description"
                name="text"
                maxlength="1000"
                rows="3"
                placeholder="补充办理背景，不填写新的员工账号或资源标识。"
              />
            </label>
          </template>
          <template v-else>
            <h2 class="form-step-title">核对服务端计划并提交</h2>
            <p class="muted">
              计划由已确认的人事记录和岗位模板生成；确认后主管与安全审批按各自关口处理。
            </p>
            <article
              v-for="person in selectedPeople"
              :key="person.person_id"
              class="review-person"
            >
              <strong>{{ person.display_name }}</strong
              ><span
                >{{ person.department_id }} · {{ person.job_role }} · HR v{{
                  person.version
                }}
                · 模板 v{{ person.template_version }}</span
              >
            </article>
            <button
              v-if="!plan || planStale || plan.status !== 'awaiting_approval'"
              type="button"
              :disabled="busy || !selectedPeople.length"
              @click="previewPlan"
            >
              {{ planStale ? "重新生成服务端计划" : "生成服务端计划" }}
            </button>
            <p v-if="planStale" class="message caution" role="status">
              人员选择或说明已修改，旧计划不能提交，请重新预览。
            </p>
            <template v-if="plan && !planStale">
              <p
                class="message"
                :class="{ error: plan.status !== 'awaiting_approval' }"
                role="status"
              >
                {{
                  plan.status === "awaiting_approval"
                    ? "服务端计划已生成，尚未执行。"
                    : plan.questions?.join("；") || "当前计划不可提交。"
                }}
              </p>
              <div
                v-if="onboarding"
                class="review-block"
                aria-label="人事与计划依据"
              >
                <h3>人事与计划依据</h3>
                <p>
                  {{ onboarding.department_id }} · {{ onboarding.job_role }} ·
                  岗位模板 v{{ onboarding.template_version }} ·
                  {{ onboarding.policy_version }}
                </p>
                <ul>
                  <li
                    v-for="record in onboarding.hr_records"
                    :key="record.person_id"
                  >
                    {{
                      selectedPeople.find(
                        (p) => p.person_id === record.person_id,
                      )?.display_name || record.person_id
                    }}
                    · HR 记录 v{{ record.version }} ·
                    {{ record.confirmed_by }} 于
                    {{ fmt(record.confirmed_at) }} 确认
                  </li>
                </ul>
                <p>
                  计划生效：{{ fmt(onboarding.effective_at) }}（Asia/Shanghai）
                  · 临时权限到期：{{
                    fmt(onboarding.access_expires_at)
                  }}（Asia/Shanghai）
                </p>
              </div>
              <PlanPreview :result="plan" />
              <p v-if="plan.procurement">
                采购审批整单金额
                {{
                  plan.procurement.approval_total_cents ??
                  plan.procurement.total_cents
                }}
                分 · 原需求已付
                {{ plan.procurement.source_revision?.paid_cents ?? 0 }} 分 ·
                本次还需支付 {{ plan.procurement.total_cents }} 分 ·
                {{ plan.procurement.policy_version
                }}<span v-if="plan.procurement.source_demand">
                  · 复用原整单
                  {{
                    plan.procurement.source_demand.request_id
                  }}，本次不再次付款</span
                >
              </p>
              <label
                v-if="plan.status === 'awaiting_approval'"
                class="checkbox-label"
              >
                <input
                  v-model="automatic"
                  type="checkbox"
                  :disabled="
                    busy || !plan.auto_confirmation || !plan.confirmation_digest
                  "
                />
                我确认此服务端计划：直属主管批准普通权限后，后台自动办理；高危权限须由另一位安全审批人批准。未到计划生效时间前不会提前办理。
              </label>
              <p
                v-if="!plan.auto_confirmation || !plan.confirmation_digest"
                class="message caution"
              >
                服务端未签发自动办理确认凭证，当前计划不能提交。
              </p>
            </template>
          </template>
        </fieldset>
        <div class="form-footer">
          <button
            v-if="step > 1"
            type="button"
            class="quiet"
            :disabled="busy"
            @click="
              step--;
              error = '';
            "
          >
            <UiIcon name="back" :size="17" /> 上一步
          </button>
          <button
            v-else
            type="button"
            class="text-button"
            :disabled="busy"
            @click="emit('cancel')"
          >
            返回工作台
          </button>
          <span class="muted">第 {{ step }} 步，共 3 步</span>
          <button
            type="submit"
            :disabled="
              busy ||
              loading ||
              previewBusy ||
              Boolean(loadError) ||
              (step === 3 &&
                plan?.status === 'awaiting_approval' &&
                !planStale &&
                !canConfirm)
            "
          >
            {{
              busy || previewBusy
                ? "正在处理…"
                : step === 1
                  ? "核对人员"
                  : step === 2
                    ? "继续预览计划"
                    : plan?.status === "awaiting_approval" && !planStale
                      ? "确认计划并提交审批"
                      : "生成服务端计划"
            }}
            <UiIcon v-if="!busy" name="arrow" :size="17" />
          </button>
        </div>
      </form>
      <aside class="form-guide">
        <div class="guide-icon"><UiIcon name="file" :size="24" /></div>
        <h3>入职办理流程</h3>
        <ul class="service-list">
          <li><UiIcon name="people" /> HR 确认的人员与日期</li>
          <li><UiIcon name="check" /> 岗位模板与计划版本</li>
          <li><UiIcon name="user" /> 直属主管审批普通权限</li>
          <li><UiIcon name="shield" /> 独立安全审批高危权限</li>
          <li><UiIcon name="refresh" /> 获准关口后后台自动办理</li>
        </ul>
        <div class="guide-note">
          <strong>授权范围</strong>
          <p>
            申请人由当前登录身份确定。只能为服务端返回且处于本人或管理范围内的人事记录发起申请。
          </p>
        </div>
        <div class="guide-note">
          <strong>临时权限</strong>
          <p>
            岗位模板和人事记录版本随计划冻结；权限到期时间按中国标准时间展示并写入授权记录。
          </p>
        </div>
      </aside>
    </div>
  </section>
</template>
