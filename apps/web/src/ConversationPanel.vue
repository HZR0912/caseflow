<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from "vue";
import PlanPreview from "./PlanPreview.vue";
import UiIcon from "./UiIcon.vue";
import { token } from "./session";
import {
  fmt,
  localToday,
  type OnboardingPersonnel,
  type PlanningInput,
} from "./workflow";

const props = defineProps<{
  busy: boolean;
  preview: (input: PlanningInput) => Promise<any>;
  api?: (path: string) => Promise<any>;
  submissionResult?: any;
  memorySelection?: Record<string, unknown>;
}>();
const emit = defineEmits<{
  submit: [input: PlanningInput];
  start: [];
  form: [];
  reset: [];
  handoff: [
    value: {
      mode: "offboarding" | "role_change";
      personId?: string;
      text?: string;
    },
  ];
  procurement: [value: { purpose?: string }];
}>();
const draft = ref("");
const turns = ref<string[]>([]);
const result = ref<any>();
const confirmedInput = ref<PlanningInput>();
const lastFingerprint = ref("");
const localError = ref("");
const autoExecute = ref(false);
const personnel = ref<OnboardingPersonnel[]>([]);
const requesterId = ref("");
const targetIds = ref<string[]>([]);
const personnelBusy = ref(false);
const personnelError = ref("");
const selectedPeople = computed(() =>
  targetIds.value
    .map((id) => personnel.value.find((person) => person.person_id === id))
    .filter((person): person is OnboardingPersonnel => Boolean(person)),
);
const supportsAuto = computed(
  () =>
    result.value?.auto_confirmation &&
    result.value?.confirmation_digest &&
    result.value?.onboarding_p5 &&
    targetIds.value.length === 1 &&
    result.value?.plan?.steps?.some(
      (s: any) => s.operation === "code.invite_member",
    ) &&
    result.value?.plan?.steps?.every(
      (s: any) =>
        [
          "identity.create_user",
          "identity.create_mailbox",
          "code.invite_member",
          "ticket.create_ticket",
        ].includes(s.operation) && s.arguments?.permission !== "admin",
    ),
);
const resetPending = ref(false);
const useOrganization = ref(false),
  usePreferences = ref(false);
const today = ref(localToday());
const resultRegion = ref<HTMLElement>();
const memory = computed<Record<string, unknown>>(() => ({
  ...props.memorySelection,
  use_organization: useOrganization.value,
  use_preferences: usePreferences.value,
}));
const fingerprint = computed(() =>
  JSON.stringify({
    turns: turns.value,
    memory: memory.value,
    targetIds: targetIds.value,
  }),
);
const stale = computed(() =>
  Boolean(
    lastFingerprint.value &&
    (fingerprint.value !== lastFingerprint.value || draft.value.trim()),
  ),
);
const ready = computed(
  () =>
    result.value?.status === "awaiting_approval" &&
    !stale.value &&
    confirmedInput.value,
);
const totalLength = computed(
  () => [...turns.value, draft.value].join("\n").length,
);
const statusText: Record<string, string> = {
  clarify: "还需要补充一些信息",
  awaiting_approval: "计划已生成，请核对后提交审批",
  denied: "当前身份无权申请这些资源，请联系管理员确认授权。",
  blocked: "内容未通过安全检查，请修改需求后重试。",
  human_review:
    "暂时无法自动规划这项需求，请联系管理员或改为明确的员工入职需求。",
  preview_unavailable: "预演服务暂不可用，尚未提交申请。请稍后重新预演。",
  evidence_only: "已找到相关制度，请核对以下原文。本次没有生成执行计划。",
  personnel_intake_required:
    "请确认人员、生效时间与业务类型后提交人员变动申请。",
  procurement_intake_required:
    "请从可信目录选择商品、数量与使用人，取得并确认报价后提交采购。文字中的价格不作为付款依据。",
};
const questions = computed<string[]>(() =>
  (result.value?.questions ?? []).map((q: string) =>
    q
      .replace("或填写 employees。", "。")
      .replace(
        "请用 facts 提供完整信息",
        "请补充明确的人员、日期和资源信息，或使用表单填写",
      )
      .replace("read、write 还是 admin", "只读、读写还是管理权限"),
  ),
);
function compatibleTarget(person: OnboardingPersonnel) {
  return (
    person.status === "confirmed" &&
    Boolean(person.template_version) &&
    Boolean(person.repo_id && person.project_id && person.email_domain)
  );
}
function toggleTarget(person: OnboardingPersonnel, checked: boolean) {
  if (checked) {
    if (!compatibleTarget(person)) return;
    targetIds.value = [person.person_id];
  } else {
    targetIds.value = targetIds.value.filter((id) => id !== person.person_id);
  }
}
async function loadPersonnel() {
  const current = generation;
  personnelBusy.value = true;
  personnelError.value = "";
  try {
    const read = async (path: string) => {
      if (props.api) return props.api(path);
      const response = await fetch(path, {
        headers: { Authorization: `Bearer ${token.value}` },
      });
      if (!response.ok)
        throw new Error(`授权人事资料读取失败 (${response.status})`);
      return response.json();
    };
    const [directory, identity] = await Promise.all([
      read("/v1/onboarding/personnel"),
      read("/v1/approval-requests/identity"),
    ]);
    if (current !== generation) return;
    personnel.value = directory.items ?? [];
    requesterId.value = identity.id ?? "";
  } catch (e) {
    if (current !== generation) return;
    personnelError.value =
      e instanceof Error ? e.message : "无法读取当前范围内的人事记录";
  } finally {
    if (current === generation) personnelBusy.value = false;
  }
}
onMounted(() => void loadPersonnel());
let generation = 0;
onUnmounted(() => {
  generation++;
});
watch(
  () => props.memorySelection,
  (value) => {
    useOrganization.value = Boolean(value?.use_organization);
    usePreferences.value = Boolean(value?.use_preferences);
  },
  { immediate: true, deep: true },
);
watch(
  () => props.submissionResult,
  (value) => {
    if (value) {
      result.value = value;
      confirmedInput.value = undefined;
      void focusResult();
    }
  },
);
async function focusResult() {
  await nextTick();
  resultRegion.value?.focus({ preventScroll: true });
  resultRegion.value?.scrollIntoView?.({
    block: "nearest",
    behavior: "smooth",
  });
}
function example() {
  draft.value =
    "下周一来 3 个实习生，做前端的，权限给到年底。麻烦准备好入职账号、邮箱和代码权限。";
}
async function preview() {
  const current = generation;
  if (props.busy) return;
  localError.value = "";
  if (personnelBusy.value) {
    localError.value = "正在读取授权范围内的人事记录，请稍候。";
    return;
  }
  const lifecycleText = /离职|辞退|转岗|调岗|岗位变更|采购|购买|订阅|席位/.test(
    [...turns.value, draft.value].join("\n"),
  );
  if (!lifecycleText && (personnelError.value || !targetIds.value.length)) {
    localError.value = personnelError.value || "请先选择一条已确认的人事记录。";
    return;
  }
  if (
    totalLength.value > 4000 ||
    (draft.value.trim() && turns.value.length >= 9)
  ) {
    localError.value =
      "本次需求最多 4,000 字、8 次补充。请编辑已有描述，合并重复信息。";
    return;
  }
  if (draft.value.trim()) {
    if (turns.value.length && draft.value.trim().length > 2000) {
      localError.value = "单次补充最多 2,000 字，请精简后发送。";
      return;
    }
    turns.value.push(draft.value.trim());
    draft.value = "";
  }
  if (!turns.value[0]?.trim() || turns.value.some((t) => !t.trim())) {
    localError.value = "请先描述你要办理的事；已有描述不能为空。";
    return;
  }
  emit("start");
  const input: PlanningInput = {
    text: turns.value[0]!,
    ...(turns.value.length > 1 ? { followups: turns.value.slice(1) } : {}),
    today: today.value,
    facts: {},
    target_person_ids: [...targetIds.value],
    memory: { ...memory.value },
  };
  confirmedInput.value = undefined;
  result.value = undefined;
  const requestedFingerprint = fingerprint.value;
  try {
    const response = await props.preview(input);
    if (
      !response ||
      current !== generation ||
      fingerprint.value !== requestedFingerprint
    )
      return;
    result.value = response;
    lastFingerprint.value = requestedFingerprint;
    if (
      response.business_type === "offboarding" ||
      response.business_type === "role_change"
    ) {
      emit("handoff", {
        mode: response.business_type,
        personId: response.target_person_id ?? response.target_person?.id,
        text: response.draft?.text,
      });
    }
    if (response.business_type === "procurement") {
      emit("procurement", { purpose: response.draft?.purpose });
    }
    if (response.status === "awaiting_approval") confirmedInput.value = input;
    await focusResult();
  } catch (e) {
    localError.value = e instanceof Error ? e.message : "预演失败，请重试。";
  }
}
function submit() {
  if (
    ready.value &&
    !props.busy &&
    confirmedInput.value &&
    supportsAuto.value &&
    autoExecute.value
  )
    emit("submit", {
      ...confirmedInput.value,
      auto_execute: true,
      confirmed_plan_digest: result.value.confirmation_digest,
      auto_confirmation: result.value.auto_confirmation,
    });
}
function reset() {
  if (props.busy) return;
  turns.value = [];
  draft.value = "";
  targetIds.value = [];
  result.value = undefined;
  confirmedInput.value = undefined;
  lastFingerprint.value = "";
  localError.value = "";
  resetPending.value = false;
  today.value = localToday();
  emit("reset");
}
</script>

<template>
  <section class="conversation-workspace" aria-label="对话办事">
    <div class="conversation-heading">
      <div>
        <p class="eyebrow">对话办事</p>
        <h1>说说你要办什么</h1>
        <p class="muted">
          目前支持员工入职办理与制度查询。先描述需求，补齐信息后看计划，再提交审批。
        </p>
      </div>
      <button class="quiet" :disabled="busy" @click="emit('form')">
        使用表单填写 <UiIcon name="arrow" :size="16" />
      </button>
    </div>
    <div
      :class="['conversation-layout', { 'has-result': result || turns.length }]"
    >
      <section class="panel conversation-input">
        <div class="conversation-intro">
          <span class="service-icon"><UiIcon name="people" :size="24" /></span>
          <div>
            <h2>把需求说清楚，其余一步步来</h2>
            <p class="muted">预演不会开通账号或修改业务资源。</p>
          </div>
        </div>
        <section
          class="review-block personnel-picker"
          aria-label="入职目标人员"
        >
          <div class="section-title">
            <h3>选择可信人事记录</h3>
            <span class="muted">{{ targetIds.length }}/1</span>
          </div>
          <p class="muted">
            申请人 {{ requesterId || "当前登录身份" }} ·
            目标人员只能从服务端按你的组织范围返回的记录中选择。描述里的姓名和账号不会创建或授权身份。
          </p>
          <p v-if="personnelBusy" role="status">正在读取人事记录…</p>
          <p v-if="personnelError" class="message error" role="alert">
            {{ personnelError }}
          </p>
          <div v-if="!personnelBusy && !personnelError" class="employee-list">
            <label
              v-for="person in personnel"
              :key="person.person_id"
              class="review-person personnel-option"
              :class="{ disabled: !compatibleTarget(person) }"
            >
              <input
                type="checkbox"
                :checked="targetIds.includes(person.person_id)"
                :disabled="
                  busy ||
                  (!compatibleTarget(person) &&
                    !targetIds.includes(person.person_id))
                "
                @change="
                  toggleTarget(
                    person,
                    ($event.target as HTMLInputElement).checked,
                  );
                  autoExecute = false;
                "
              />
              <span>
                <strong>{{ person.display_name }}</strong>
                <span>{{ person.username }} · {{ person.job_role }}</span>
                <small>
                  部门 {{ person.department_id }} · {{ person.status }} · HR v{{
                    person.version
                  }}
                  · 模板
                  {{
                    person.template_version
                      ? `v${person.template_version}`
                      : "待配置"
                  }}
                </small>
              </span>
            </label>
            <p v-if="!personnel.length" class="muted">
              当前身份没有可见的人事记录。请 HR
              先完成人事确认，或联系直属主管办理。
            </p>
          </div>
        </section>
        <ol
          v-if="turns.length"
          class="conversation-turns"
          aria-label="本次需求记录"
        >
          <li v-for="(turn, index) in turns" :key="index">
            <strong>{{
              index === 0 ? "我的需求" : "补充信息 " + index
            }}</strong>
            <p>{{ turn }}</p>
            <details>
              <summary>编辑这段描述</summary>
              <label :for="'turn-' + index">{{
                index === 0 ? "原始需求" : "已发送的补充 " + index
              }}</label
              ><textarea
                :id="'turn-' + index"
                v-model="turns[index]"
                :disabled="busy"
                rows="4"
                :maxlength="index ? 2000 : 4000"
              />
            </details>
          </li>
        </ol>
        <template v-if="turns.length">
          <button
            v-if="!resetPending"
            type="button"
            class="text-button"
            :disabled="busy"
            @click="resetPending = true"
          >
            清空草稿，开始新需求
          </button>
          <div v-else class="message caution">
            <p>清空本次未提交的描述和预览，开始另一份需求？</p>
            <div class="actions">
              <button
                type="button"
                class="quiet"
                :disabled="busy"
                @click="resetPending = false"
              >
                继续当前需求</button
              ><button type="button" :disabled="busy" @click="reset">
                清空并开始
              </button>
            </div>
          </div>
        </template>
        <form @submit.prevent="preview">
          <label for="request-message">{{
            turns.length ? "补充或修改需求" : "你想办理什么？"
          }}</label>
          <textarea
            id="request-message"
            v-model="draft"
            :disabled="busy"
            :maxlength="turns.length ? 2000 : 4000"
            :rows="turns.length ? 4 : 5"
            :placeholder="
              turns.length
                ? '例如：邮箱域 example.com，仓库 frontend，项目 onboarding，只读权限。'
                : '例如：下周一来 3 个实习生，做前端的，权限给到年底。麻烦把入职环境准备好。'
            "
          />
          <p class="muted">
            服务端会使用已选择的人员 ID、HR
            记录和岗位模板。补充文字只用于解释需求，不能替换人员或资源标识。
          </p>
          <p v-if="turns.length" class="muted">
            补充会保留前面的信息；明确重述的字段以最新一次为准。修改名单时请提供完整名单，如张三(zhangsan)、李四(lisi)。
          </p>
          <div v-else class="conversation-examples">
            <button
              type="button"
              class="text-button"
              :disabled="busy"
              @click="example"
            >
              试填：实习生入职
            </button>
          </div>
          <div class="memory-options">
            <label
              ><input
                v-model="useOrganization"
                type="checkbox"
                :disabled="busy"
              />
              使用组织默认资料</label
            ><label
              ><input
                v-model="usePreferences"
                type="checkbox"
                :disabled="busy"
              />
              使用个人偏好</label
            >
          </div>
          <p v-if="memory.session_id" class="muted">
            已选用个人设置中的会话资料（版本 {{ memory.session_version }}）。
          </p>
          <p class="muted">
            {{ totalLength }} / 4,000 字 ·
            未提交的描述仅保留在当前页面，刷新或退出后清除。
          </p>
          <p v-if="localError" class="message error" role="alert">
            {{ localError }}
          </p>
          <button
            type="submit"
            :disabled="busy || (!draft.trim() && !turns.length)"
          >
            <UiIcon name="arrow" :size="17" />{{
              busy
                ? "正在处理…"
                : draft.trim() && turns.length
                  ? "发送补充并更新计划"
                  : turns.length
                    ? "重新预演"
                    : "生成办事计划"
            }}
          </button>
        </form>
      </section>
      <section
        v-if="result || turns.length"
        ref="resultRegion"
        class="panel conversation-result"
        tabindex="-1"
        aria-label="计划预览"
        aria-live="polite"
        :aria-busy="busy"
      >
        <div class="section-title">
          <h2>计划预览</h2>
          <span class="badge neutral">尚未正式执行</span>
        </div>
        <template v-if="result">
          <p
            :class="[
              'message',
              result.status === 'awaiting_approval' ? '' : 'caution',
            ]"
          >
            {{
              statusText[result.status] ||
              "暂时无法生成可提交的计划，请核对需求后重试。"
            }}
          </p>
          <a
            v-if="result.status === 'personnel_intake_required' && !stale"
            href="#personnel"
          >
            {{
              result.business_type === "offboarding"
                ? "办理离职交接"
                : "办理转岗调权"
            }}
          </a>
          <a
            v-if="result.status === 'procurement_intake_required' && !stale"
            href="#procurement"
          >
            核对采购需求并取得可信报价
          </a>
          <ul v-if="questions.length" class="clarification-questions">
            <li v-for="q in questions" :key="q">{{ q }}</li>
          </ul>
          <p v-if="stale" class="message caution" role="status">
            需求或资料选择已修改。请重新预演后再提交审批。
          </p>
          <section
            v-if="result.onboarding_p5"
            class="review-block"
            aria-label="人事与模板依据"
          >
            <h3>人事与模板依据</h3>
            <p>
              {{ result.onboarding_p5.department_id }} ·
              {{ result.onboarding_p5.job_role }} · 岗位模板 v{{
                result.onboarding_p5.template_version
              }}
              · {{ result.onboarding_p5.policy_version }}
            </p>
            <ul>
              <li
                v-for="record in result.onboarding_p5.hr_records"
                :key="record.person_id"
              >
                {{
                  selectedPeople.find(
                    (person) => person.person_id === record.person_id,
                  )?.display_name || record.person_id
                }}
                · HR 记录 v{{ record.version }} · {{ record.confirmed_by }} 于
                {{ fmt(record.confirmed_at) }} 确认
              </li>
            </ul>
            <p>
              计划生效：{{
                fmt(result.onboarding_p5.effective_at)
              }}（Asia/Shanghai） · 临时权限到期：{{
                fmt(result.onboarding_p5.access_expires_at)
              }}（Asia/Shanghai）
            </p>
          </section>
          <PlanPreview :result="result" />
          <div
            v-if="result.status === 'awaiting_approval'"
            class="plan-confirm"
          >
            <p>
              确认后提交审批。服务端会再次核验 HR
              记录和模板版本；未到计划生效时间前不会提前创建或激活资源。
            </p>
            <label v-if="supportsAuto">
              <input
                v-model="autoExecute"
                type="checkbox"
                :disabled="busy || !ready"
              />
              确认此计划：主管批准普通权限后后台自动办理；高危权限须由另一位安全审批人批准。失败时保留已发生效果并按本次收据处理。
            </label>
            <p v-else class="message caution">
              该计划缺少 P5 人事依据或服务端确认凭证，不能提交自动办理。
            </p>
            <button
              :disabled="busy || !ready || !supportsAuto || !autoExecute"
              @click="submit"
            >
              确认计划并提交审批
            </button>
          </div>
        </template>
        <div v-else class="list-empty">
          <UiIcon :name="busy ? 'refresh' : 'file'" :size="32" />
          <h3>{{ busy ? "正在理解需求并检查可行性…" : "尚未取得预演结果" }}</h3>
          <p>
            {{
              busy
                ? "系统会检查信息、制度依据与资源权限。"
                : "你的描述已保留，点击“重新预演”继续。"
            }}
          </p>
        </div>
      </section>
    </div>
  </section>
</template>
