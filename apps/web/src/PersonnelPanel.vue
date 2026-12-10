<script setup lang="ts">
import BusinessSummary from './BusinessSummary.vue';
import { onMounted, onUnmounted, ref, watch } from "vue";
import { ApiError } from "./session";
import UiIcon from "./UiIcon.vue";
import CorrectionPanel from "./CorrectionPanel.vue";
import StageTimeline from "./StageTimeline.vue";
import PlanDag from "./PlanDag.vue";
import { nextAction, operationName, stageName } from "./workflow";

const props = defineProps<{
  api: (path: string, init?: RequestInit) => Promise<any>;
  identity: {
    id: string;
    role: string;
    roles?: string[];
    tenant: string;
    department_id?: string | null;
  };
  capabilities?: {
    can_prepare_personnel?: boolean;
    can_confirm_personnel?: boolean;
    can_review_handover?: boolean;
    can_authorize_recovery?: boolean;
    managed_departments?: string[];
  };
  initialMode?: "offboarding" | "role_change";
  initialPersonId?: string;
  initialRequestId?: string;
  initialText?: string;
  correction?: any;
}>();
const emit = defineEmits<{ openRequest: [id: string] }>();
// 工作台业务切换通过 initialMode 进入；页面内仍可切换，但不会改变服务端身份。
const mode = ref<"offboarding" | "role_change">(
  props.initialMode === "role_change" ? "role_change" : "offboarding",
);
const correction = ref<any>(props.correction || null);
const preview = ref<any>(null);
let previewBody = "";
let inputVersion = 0;
function resumeCorrection(entry: any) {
  if (busy.value || submitUncertain.value) return;
  correction.value = entry;
  mode.value = entry.business_type;
  text.value = "";
  effective.value = "";
  attempt = null;
}
watch(
  () => props.initialMode,
  (value) => {
    if (value && value !== mode.value) mode.value = value;
  },
);
const person = ref(props.identity.id);
const destination = ref("");
const job = ref("");
const effective = ref("");
const text = ref("");
const departureType = ref("resignation");
const items = ref<any[]>([]);
const grants = ref<any[]>([]);
const selected = ref<any>(null);
const assignments = ref<Record<string, string>>({});
const renewals = ref<Record<number, { until: string; reason: string }>>({});
const error = ref("");
const cancelReason = ref("");
const busy = ref(false);
const allowed = (name: string) =>
  selected.value?.actions?.[name]?.allowed === true;
const inventoryStates: Record<string, string> = {
  complete: "盘点完成",
  empty: "已确认零资源",
  forbidden: "缺少读取权限",
  failed: "盘点失败",
  incomplete: "盘点未完成",
  not_started: "尚无完整盘点证据",
};
const systemNames: Record<string, string> = {
  identity: "账号与邮箱",
  code: "代码仓库",
  ticket: "工单",
  money: "软件席位与订阅",
};
const states: Record<string, string> = {
  waiting_handover_review: "待主管交接审核",
  waiting_security: "最终安全审批",
  waiting_approval: "待职责审批",
  partial_complete: "部分完成，仍有事项待处置",
  completed: "办理完成",
  recovery_completed: "原岗位差异已恢复，目标转岗未完成",
  reclaiming: "回收中",
  waiting_hr: "等待 HR 确认",
  queued: "校验中",
  waiting_effective: "待生效",
  waiting_receivers: "等待接收",
  waiting_manager: "待主管审批",
  pending_assignment: "等待指派",
  manual_required: "需人工处理",
  superseded: "已被新版本替代",
  awaiting_approval: "等待审批",
  pending_assignment_gate: "无合格审批人",
  running: "回收中",
  blocked: "部分完成或受阻",
  succeeded: "办理完成",
  cancelled: "已取消",
  rejected: "已拒绝",
  expired: "已过期",
  hr_confirmed: "HR 已确认人员与日期",
  recipient_accepted: "接收人已确认交接版本",
  role_department_confirmed: "部门已确认本次岗位范围",
  handover_reviewed: "主管已核对交接清单",
  returned_for_correction: "已退回补充，原授权停止",
  inventory_incomplete: "盘点未完成，等待核对",
};
const gateNames: Record<string, string> = {
  foundation: "主管交接审核",
  access: "权限回收安全审批",
  finance: "席位回收财务审批",
  identity: "最终封禁安全审批",
  new_access: "目标部门新增授权审批",
};
const resourceStates: Record<string, string> = {
  confirmed: "收据已确认",
  retain: "保留",
  pending_disposal: "待单独处置",
  blocked: "受阻",
  succeeded: "效果待核验",
  failed: "失败",
  not_executed: "尚未执行",
  running: "办理中",
  pending: "尚未执行",
};
const destinations: Record<string, string> = {
  retain: "保留",
  transfer: "交接 / 调权",
  revoke: "回收",
  grant: "新增授权",
  blocked: "受阻",
};
const reasons: Record<string, string> = {
  effective_at_pending: "尚未到 HR 确认的生效时间",
  personnel_inventory_incomplete: "四系统盘点不完整，停止办理",
  personnel_complete_inventory_authority_unassigned:
    "尚无具有完整盘点职责的办理人",
  personnel_receiver_acceptance_changed: "接收人资格或确认依据已变化",
  personnel_directory_changed: "人员或组织信息已变化，需要重新核验",
  role_change_destination_department_confirmation_required:
    "等待目标部门独立授权",
  expiry_grant_superseded_or_inactive: "原授权已续期、撤销或失效，本任务停止",
};
function date(value?: string) {
  return value
    ? new Intl.DateTimeFormat("zh-CN", {
        timeZone: "Asia/Shanghai",
        dateStyle: "medium",
        timeStyle: "medium",
        hour12: false,
      }).format(new Date(value)) + " (Asia/Shanghai)"
    : "尚未确认";
}
function utc(value: string) {
  if (!value) throw new Error("请选择生效时间");
  return new Date(value + ":00+08:00").toISOString();
}
let timer: ReturnType<typeof setInterval> | undefined;
let generation = 0;
let detailGeneration = 0;
let detailTarget: string | null = null;
let listGeneration = 0;
type PersonnelAttempt = { body: string; key: string; confirmation: string; correctionId?: string };
let attempt: PersonnelAttempt | null = null;
const submitUncertain = ref(false);
async function load() {
  const current = generation;
  const list = ++listGeneration;
  try {
    const result = await props.api("/v1/personnel/requests");
    const temporary = await props.api("/v1/personnel/temporary-grants");
    if (current !== generation || list !== listGeneration) return;
    items.value = result.items;
    grants.value = temporary.items;
    // This endpoint returns the complete currently readable list. A removed
    // object must disappear immediately, even if an earlier detail is hanging.
    const currentTarget = detailTarget || selected.value?.id;
    if (
      currentTarget &&
      !items.value.some((item) => item.id === currentTarget)
    ) {
      detailGeneration++;
      detailTarget = null;
      selected.value = null;
      assignments.value = {};
      error.value = "该申请已不在当前可读范围，请联系相应负责人。";
    }
    if (selected.value) await select(selected.value.id);
  } catch (e: any) {
    if (current === generation && list === listGeneration) {
      detailGeneration++;
      detailTarget = null;
      items.value = [];
      grants.value = [];
      selected.value = null;
      error.value = e.message;
    }
  }
}
async function select(id: string, navigate = false) {
  const current = generation;
  const detail = ++detailGeneration;
  detailTarget = id;
  if (selected.value?.id !== id) selected.value = null;
  try {
    const result = await props.api("/v1/personnel/requests/" + id);
    if (current === generation && detail === detailGeneration) {
      selected.value = result;
      if (navigate) emit("openRequest", id);
    }
  } catch (e: any) {
    if (current === generation && detail === detailGeneration) {
      detailTarget = null;
      selected.value = null;
      error.value = e.message;
    }
  }
}
async function action(path: string, body: any, method = "POST") {
  if (busy.value) return;
  const current = generation;
  busy.value = true;
  error.value = "";
  try {
    const result = await props.api(path, {
      method,
      body: JSON.stringify(body),
    });
    if (current !== generation) return;
    if (path.endsWith("/replan") && result.id) selected.value = result;
    await load();
  } catch (e: any) {
    if (current === generation) error.value = e.message;
  } finally {
    if (current === generation) busy.value = false;
  }
}
async function submit() {
  if (busy.value) return;
  const current = generation;
  const version = inputVersion;
  busy.value = true;
  error.value = "";
  try {
    const body = submitUncertain.value && attempt ? attempt.body : JSON.stringify({
      business_type: mode.value,
      target_person_id: person.value,
      text: text.value,
      proposed_effective_at: utc(effective.value),
      departure_type: departureType.value,
      ...(mode.value === "role_change"
        ? {
            target_department_id: destination.value,
            target_job_role: job.value,
          }
        : {}),
      auto_execute: true,
    });
    if (!submitUncertain.value && (!preview.value || previewBody !== body)) {
      const result = await props.api("/v1/personnel/preview", {
        method: "POST",
        body,
      });
      if (current !== generation || version !== inputVersion) return;
      preview.value = result;
      previewBody = body;
      return;
    }
    const correctionId = correction.value?.id;
    const pending = submitUncertain.value && attempt ? attempt : {
      body,
      key: attempt?.body === body && attempt.correctionId === correctionId ? attempt.key : crypto.randomUUID(),
      confirmation: preview.value.confirmation,
      correctionId,
    };
    attempt = pending;
    let result;
    try {
      result = await props.api("/v1/personnel/requests", {
        method: "POST",
        body: pending.body,
        headers: {
          "Idempotency-Key": pending.key,
          "Personnel-Confirmation": pending.confirmation,
          ...(pending.correctionId ? { "Correction-Id": pending.correctionId } : {}),
        },
      });
    } catch (e) {
      if (current === generation) {
        if (!submitUncertain.value && e instanceof ApiError && e.status === 409 &&
          e.code === "personnel_confirmation_expired_or_changed") {
          if (version === inputVersion && correctionId === correction.value?.id) {
            preview.value = null;
            previewBody = "";
          }
        } else if (submitUncertain.value || !(e instanceof ApiError) || e.status < 400 || e.status === 408 || e.status >= 500 || e.status === 409) {
          submitUncertain.value = true;
        }
      }
      throw e;
    }
    if (current !== generation) return;
    submitUncertain.value = false;
    selected.value = result;
    correction.value = null;
    attempt = null;
    preview.value = null;
    await load();
  } catch (e: any) {
    if (current === generation) error.value = e.message;
  } finally {
    if (current === generation) busy.value = false;
  }
}
async function confirm() {
  try {
    await action(
      `/v1/personnel/requests/${selected.value.id}/hr-confirmation`,
      {
        expected_version: selected.value.version,
        effective_at: utc(effective.value),
        departure_type: departureType.value,
        employment_status:
          selected.value.mode === "role_change"
            ? "confirmed_active"
            : "confirmed_departing",
      },
    );
  } catch (e: any) {
    error.value = e.message;
  }
}
async function confirmDepartment(side: "source" | "destination") {
  await action(
    `/v1/personnel/requests/${selected.value.id}/department-review/${side}`,
    { expected_version: selected.value.version },
  );
}
async function review() {
  await action(`/v1/personnel/requests/${selected.value.id}/handover-review`, {
    expected_version: selected.value.version,
    reason: "主管确认交接清单、接收确认及差异恢复边界",
    failure_policy: "manual_receipt_bound_restore_preserve_common",
  });
}
async function assign() {
  await action(
    `/v1/personnel/requests/${selected.value.id}/recipients`,
    {
      expected_version: selected.value.version,
      recipients: selected.value.required_recipients.map((key: string) => ({
        system: key.split("/")[0],
        resource_id: key.slice(key.indexOf("/") + 1),
        account_id: assignments.value[key] || "",
      })),
    },
    "PUT",
  );
}
async function renew(grant: any) {
  try {
    const proposal = renewals.value[grant.id];
    await action(`/v1/personnel/temporary-grants/${grant.id}/renewal`, {
      expected_version: grant.grant_version,
      expires_at: utc(proposal?.until || ""),
      reason: proposal?.reason || "",
    });
  } catch (e: any) {
    error.value = e.message;
  }
}
watch(
  () => JSON.stringify(props.identity),
  () => {
    generation++;
    detailTarget = null;
    selected.value = null;
    items.value = [];
    grants.value = [];
    assignments.value = {};
    renewals.value = {};
    correction.value = null;
    text.value = "";
    effective.value = "";
    attempt = null;
    submitUncertain.value = false;
    busy.value = false;
    preview.value = null;
    person.value = props.identity.id;
    void load();
  },
);
watch(mode, () => {
  preview.value = null;
  attempt = null;
  destination.value = "";
  job.value = "";
  // A reason for leaving is not a role-change fact.  Reset all fields whose
  // meaning is owned by the previous business type rather than silently
  // carrying them into the next request.
  text.value = "";
  departureType.value = "resignation";
  effective.value = "";
  person.value = props.identity.id;
  assignments.value = {};
});
watch([mode, person, text, effective, departureType, destination, job], () => {
  inputVersion++;
  preview.value = null;
});
watch(
  () => props.initialPersonId,
  (value) => {
    if (value) person.value = value;
  },
  { immediate: true },
);
onMounted(() => {
  const current = generation;
  void load().then(() => {
    if (current === generation && props.initialRequestId)
      return select(props.initialRequestId);
  });
  timer = setInterval(load, 3000);
});
onUnmounted(() => {
  generation++;
  clearInterval(timer);
});
</script>

<template>
  <section class="personnel-workspace">
    <header class="personnel-heading">
      <h2>人员变动与到期回收</h2>
      <button type="button" title="刷新" aria-label="刷新" @click="load">
        <UiIcon name="refresh" />
      </button>
    </header>
    <p v-if="error" class="personnel-error" role="alert">{{ error }}</p>
    <section v-if="initialText" aria-label="自然语言需求核对">
      <p>{{ initialText }}</p>
      <button type="button" :disabled="busy" @click="text = initialText">
        确认将描述作为本次申请事由
      </button>
      <p>请核对业务类型、人员和生效时间；部门与权限仍按服务端校验。</p>
    </section>
    <form class="personnel-form" @submit.prevent="submit">
      <fieldset :disabled="busy || submitUncertain" style="display: contents">
      <label
        >业务<select v-model="mode" name="business_type" :disabled="busy || submitUncertain">
          <option value="offboarding">离职交接</option>
          <option value="role_change">转岗调权</option>
        </select></label
      >
      <label
        >人员 ID<input
          v-model="person"
          name="target_person_id"
          required
          aria-label="人员 ID"
      /></label>
      <label
        >生效时间 (Asia/Shanghai)<input
          v-model="effective"
          name="proposed_effective_at"
          type="datetime-local"
          required
      /></label>
      <label v-if="mode === 'offboarding'"
        >离职类型<select v-model="departureType" name="departure_type">
          <option value="resignation">主动离职</option>
          <option value="termination">解除合同</option>
          <option value="contract_end">合同到期</option>
        </select></label
      >
      <template v-else
        ><label
          >目标部门<input
            v-model="destination"
            name="target_department_id"
            required /></label
        ><label
          >目标岗位<input
            v-model="job"
            name="target_job_role"
            required /></label
      ></template>
      <label class="personnel-wide"
        >事由<textarea v-model="text" name="text" rows="2" />
      </label>
      </fieldset>
      <button class="primary" type="submit" :disabled="busy">
        <UiIcon name="plus" />{{
          submitUncertain ? "按原键重试提交" : preview ? "确认预览并授权受限自动办理" : "核对申请与办理范围"
        }}
      </button>
      <section v-if="preview" class="personnel-wide" aria-label="人员申请确认">
        <p>
          业务：{{
            preview.business_type === "role_change" ? "转岗调权" : "离职交接"
          }}
          · 人员 {{ preview.confirmed_input.target_person_id }}
        </p>
        <p>
          事由：{{ preview.confirmed_input.text }} · 生效
          {{ date(preview.confirmed_input.proposed_effective_at) }}
        </p>
        <p v-if="preview.confirmed_input.target_department_id">
          目标部门 {{ preview.confirmed_input.target_department_id }} · 岗位
          {{ preview.confirmed_input.target_job_role }}
        </p>
        <p>{{ preview.next_responsibility }}。{{ preview.effects }}</p>
      </section>
    </form>
    <div class="personnel-columns">
      <div>
        <h3>办理记录</h3>
        <p v-if="!items.length">暂无申请</p>
        <button
          v-for="item in items"
          :key="item.id"
          type="button"
          class="personnel-row"
          @click="select(item.id, true)"
        >
          <span
            >{{
              item.mode === "offboarding"
                ? "离职"
                : item.mode === "expiry"
                  ? "到期"
                  : "转岗"
            }}
            · {{ item.person_id }}</span
          >
          <span>{{ states[item.status] || item.status }}</span>
        </button>
      </div>
      <section v-if="selected" class="personnel-detail">
        <form
          v-if="allowed('cancel')"
          @submit.prevent="
            action(`/v1/personnel/requests/${selected.id}/cancel`, {
              expected_version: selected.version,
              reason: cancelReason,
            })
          "
        >
          <label
            >取消原因<input v-model="cancelReason" required maxlength="500"
          /></label>
          <button :disabled="busy || !cancelReason.trim()">
            取消尚未执行的申请
          </button>
        </form>
        <CorrectionPanel
          :key="selected.id"
          :record="selected"
          kind="personnel"
          :api="api"
          :can-return="allowed('return_correction')"
          :requester="selected.requester === identity.id"
          @refresh="load"
          @resume="resumeCorrection"
          @open="select"
        />
        <h3>
          {{ selected.target_person_id }} ·
          {{ states[selected.status] || selected.status }}
        </h3>
        <p>
          申请人 {{ selected.requester }} · 部门 {{ selected.department_id }} ·
          版本 {{ selected.version }}
        </p>
        <p>生效时间：{{ date(selected.effective_at) }}</p>
        <section v-if="selected.followup" aria-label="当前可联系处理人">
          <p v-if="selected.followup.candidate_ids.length">
            可联系处理人：{{
              selected.followup.candidate_ids.join("、")
            }}。可联系其核对剩余范围；尚未分派处理任务。
          </p>
          <p v-else>
            待配置或指派合格处理人，请联系组织管理员配置有当前范围权限的 HR。
          </p>
        </section>
        <section
          v-if="selected.inventory_summary?.length"
          aria-label="四系统盘点完整性"
        >
          <h4>四系统盘点完整性</h4>
          <div
            v-for="system in selected.inventory_summary"
            :key="system.system"
          >
            <p>
              {{ systemNames[system.system] || "业务系统" }} ·
              {{ inventoryStates[system.status] }}
              <span v-if="system.count !== null"> · {{ system.count }} 项</span>
              <span v-if="system.observed_at">
                · {{ date(system.observed_at) }}</span
              >
            </p>
            <details>
              <summary>盘点来源详情</summary>
              系统标识 {{ system.system }} · 版本
              {{ system.version || "尚未取得完整版本" }}
            </details>
          </div>
        </section>
        <p v-if="selected.execution?.current_gate">
          {{
            gateNames[selected.execution.current_gate] ||
            selected.execution.current_gate
          }}
        </p>
        <p v-if="selected.reason" role="status">
          {{ reasons[selected.reason] || selected.reason }}
        </p>
        <button
          v-if="allowed('hr_confirm')"
          :disabled="busy || !effective"
          @click="confirm"
        >
          <UiIcon name="check" />HR 确认人员与生效时间
        </button>
        <form
          v-if="selected.required_recipients.length && allowed('assign')"
          aria-label="交接接收人分配"
          @submit.prevent="assign"
        >
          <label v-for="key in selected.required_recipients" :key="key"
            >{{ key }} 接收账号<input v-model="assignments[key]" required
          /></label>
          <button :disabled="busy">
            <UiIcon name="people" />保存交接接收人
          </button>
        </form>
        <div
          v-for="recipient in selected.recipients"
          :key="recipient.system + recipient.resource_id"
        >
          <p>
            {{
              selected.checklist.find(
                (i: any) =>
                  i.system === recipient.system &&
                  i.resource_id === recipient.resource_id,
              )?.object_name || "交接对象待核对"
            }}
            · 接收人：{{
              selected.checklist.find(
                (i: any) =>
                  i.system === recipient.system &&
                  i.resource_id === recipient.resource_id,
              )?.business_changes?.[0]?.after || "名称未提供，待核对"
            }}
          </p>
          <details>
            <summary>接收关联详情</summary>
            {{ recipient.resource_id }} · {{ recipient.account_id }} ·
            {{ recipient.person_id }}
          </details>
          <p v-if="recipient.accepted">
            已确认接收 · 版本 {{ recipient.confirmation_version }}
          </p>
          <button
            v-if="
              allowed('accept') &&
              selected.actions.accept.scope.resource_keys.includes(
                recipient.system + '/' + recipient.resource_id,
              ) &&
              !recipient.accepted
            "
            :disabled="busy"
            @click="
              action(`/v1/personnel/requests/${selected.id}/acceptance`, {
                expected_version: selected.version,
                resource_key: recipient.system + '/' + recipient.resource_id,
                account_id: recipient.account_id,
              })
            "
          >
            <UiIcon name="check" />确认接收
          </button>
        </div>
        <button
          v-if="allowed('handover_review')"
          :disabled="busy"
          @click="review"
        >
          <UiIcon name="review" />确认交接清单与差异恢复策略
        </button>
        <div v-if="selected.mode === 'role_change'">
          <p>
            源部门 {{ selected.department_id }} 确认：{{
              selected.role_change_reviews?.source_review?.actor || "待确认"
            }}
          </p>
          <button
            v-if="
              allowed('source_review') &&
              !selected.role_change_reviews?.source_review
            "
            :disabled="busy || !!selected.execution"
            @click="confirmDepartment('source')"
          >
            确认源部门交接与撤权范围
          </button>
          <p>
            目标部门 {{ selected.target_department_id }} 确认：{{
              selected.role_change_reviews?.destination_review?.actor ||
              "待确认"
            }}
          </p>
          <button
            v-if="
              allowed('destination_review') &&
              !selected.role_change_reviews?.destination_review
            "
            :disabled="busy || !!selected.execution"
            @click="confirmDepartment('destination')"
          >
            确认目标岗位与新增权限范围
          </button>
        </div>
        <a v-if="selected.execution" :href="'#request/' + selected.execution.id"
          >查看关口与批准依据</a
        >
        <section v-if="selected.approval_view" aria-label="统一办理进度">
          <BusinessSummary v-if="selected.approval_view.business" :business="selected.approval_view.business" />
          <h4>
            {{
              stageName(
                selected.approval_view,
                selected.approval_view.current_gate,
              )
            }}
          </h4>
          <p v-if="selected.status === 'partial_complete'">
            已确认的办理效果保留；仍有未完成事项，可联系候选处理人（尚未指派）：
            {{
              selected.next_responsible_person || "待指派有目标范围权限的 HR"
            }}
            ，核对下方清单。
          </p>
          <p v-else>{{ nextAction(selected.approval_view) }}</p>
          <StageTimeline :selected="selected.approval_view" :api="api" />
          <details><summary>辅助办理记录与真实依赖</summary><PlanDag
            :steps="selected.approval_view.snapshot?.plan?.steps || []"
          /></details>
        </section>
        <div
          v-if="
            selected.execution &&
            !['superseded', 'recovery_completed'].includes(selected.status) &&
            ['blocked', 'cancelled', 'expired', 'rejected'].includes(
              selected.execution.status,
            )
          "
        >
          <p>
            原执行已停止。可联系候选处理人（尚未指派）：{{
              selected.next_responsible_person || "待配置或指派合格处理人"
            }}；恢复先核对原收据及当前资源，重新授予需独立审批。
          </p>
          <button
            v-if="allowed('recovery')"
            :disabled="busy"
            @click="
              action(`/v1/personnel/requests/${selected.id}/recovery`, {
                expected_version: selected.version,
              })
            "
          >
            对账并申请最小差异恢复
          </button>
          <button
            v-if="
              allowed('replan') &&
              (!selected.recovery?.execution_id ||
                ['blocked', 'cancelled', 'expired', 'rejected'].includes(
                  selected.recovery.execution_status,
                ))
            "
            :disabled="busy"
            @click="
              action(`/v1/personnel/requests/${selected.id}/replan`, {
                expected_version: selected.version,
              })
            "
          >
            仅对未完成范围重新办理（需重新确认）
          </button>
          <p v-if="selected.recovery">
            恢复：{{
              states[
                selected.recovery.execution_status || selected.recovery.status
              ] || selected.recovery.status
            }}
            {{ selected.recovery.reason }}
          </p>
          <a
            v-if="selected.recovery?.execution_id"
            :href="'#request/' + selected.recovery.execution_id"
            >办理恢复审批与查看收据</a
          >
        </div>
        <div class="personnel-table">
          <table v-if="selected.checklist.length">
            <thead>
              <tr>
                <th>系统 / 资源</th>
                <th>处置</th>
                <th>批准差异 / 期限</th>
                <th>实际结果</th>
                <th>负责人</th>
              </tr>
            </thead>
            <tbody>
              <tr
                v-for="item in selected.checklist"
                :key="item.system + item.resource_id"
              >
                <td>
                  {{ item.system_label || item.system }} ·
                  {{ item.object_name || "对象名称待核对" }}
                  <details>
                    <summary>对象标识</summary>
                    {{ item.resource_id }}
                  </details>
                </td>
                <td>
                  {{
                    item.reason === "subscription_requires_separate_action"
                      ? "订阅待单独处置；未退款"
                      : destinations[item.destination] || item.destination
                  }}
                </td>
                <td>
                  <p
                    v-for="(change, index) in item.business_changes || []"
                    :key="index"
                  >
                    {{
                      change.basis === "receipt"
                        ? "原收据已确认"
                        : change.basis === "unknown"
                          ? "结果未知，待核对"
                          : "预演，尚未执行"
                    }}
                    · {{ change.label }}：{{ change.before }} →
                    {{ change.after }}
                  </p>
                  <span v-if="item.actual?.repo_id"
                    >仓库 {{ item.actual.repo_id }} ·
                  </span>
                  <span v-if="item.actual?.project_id"
                    >项目 {{ item.actual.project_id }} ·
                  </span>
                  <span v-if="item.actual?.previous_permission"
                    >{{ item.actual.previous_permission }} →
                  </span>
                  <span v-if="item.actual?.permission">{{
                    item.actual.permission
                  }}</span>
                  <span v-if="item.actual?.expires_at">
                    · {{ date(item.actual.expires_at) }}</span
                  >
                </td>
                <td>{{ resourceStates[item.execution_status] || "待核验" }}</td>
                <td>
                  {{
                    item.responsible_person
                      ? (item.execution_status === "confirmed"
                          ? "办理时确认人："
                          : "可联系处理人：") + item.responsible_person
                      : "待指派合格处理人"
                  }}
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <h4 v-if="selected.execution?.effects?.length">已确认效果</h4>
        <div
          v-for="effect in selected.execution?.effects || []"
          :key="effect.receipt_key"
        >
          <p>
            {{ operationName(effect.operation) }} ·
            {{
              selected.checklist.find(
                (i: any) =>
                  i.system === effect.system &&
                  i.resource_id === effect.resource_id,
              )?.object_name || "对象名称待核对"
            }}
          </p>
          <details>
            <summary>收据详情</summary>
            {{ effect.resource_id }} · <code>{{ effect.receipt_key }}</code>
          </details>
        </div>
        <section
          v-if="selected.execution?.retained_effects?.length"
          aria-label="保留的原版本效果"
        >
          <h4>保留的原版本效果</h4>
          <p>以下变化已由原收据确认，本版本不会重复办理。</p>
          <p
            v-for="effect in selected.execution.retained_effects"
            :key="effect.receipt_key"
          >
            {{ operationName(effect.operation) }} · {{ effect.resource_id }} ·
            {{ effect.confirmed ? "原收据已确认" : "原收据待核验" }}
            <code>{{ effect.receipt_key }}</code>
          </p>
        </section>
        <ol class="personnel-timeline">
          <li v-for="event in selected.events" :key="event.id">
            <time>{{ date(event.created_at) }}</time>
            {{ states[event.status] || event.status }} · {{ event.actor }}
          </li>
        </ol>
      </section>
    </div>
    <h3>临时授权</h3>
    <div v-for="grant in grants" :key="grant.id" class="personnel-grant">
      <p>
        #{{ grant.id }} · {{ grant.person_id }} · {{ grant.resource_id }} · v{{
          grant.grant_version
        }}
        · {{ grant.status }}
      </p>
      <p>
        {{ date(grant.expires_at) }} ·
        {{ grant.expiry_authorized ? "已批准到期回收" : "到期回收待授权" }}
      </p>
      <button
        v-if="grant.actions?.authorize_expiry"
        :disabled="busy"
        @click="
          action(
            `/v1/personnel/temporary-grants/${grant.id}/expiry-authorization`,
            { expected_version: grant.grant_version },
          )
        "
      >
        <UiIcon name="clock" />批准该项到期回收
      </button>
      <form v-if="grant.actions?.renew" @submit.prevent="renew(grant)">
        <label
          >续期至 (Asia/Shanghai)<input
            type="datetime-local"
            required
            :value="renewals[grant.id]?.until || ''"
            @input="
              renewals[grant.id] = {
                reason: renewals[grant.id]?.reason || '',
                until: ($event.target as HTMLInputElement).value,
              }
            "
        /></label>
        <label
          >续期依据<input
            required
            maxlength="500"
            :value="renewals[grant.id]?.reason || ''"
            @input="
              renewals[grant.id] = {
                until: renewals[grant.id]?.until || '',
                reason: ($event.target as HTMLInputElement).value,
              }
            "
        /></label>
        <button :disabled="busy"><UiIcon name="clock" />批准续期</button>
      </form>
    </div>
  </section>
</template>

<style scoped>
.personnel-heading {
  display: flex;
  align-items: center;
  justify-content: space-between;
}
.personnel-workspace {
  min-width: 0;
}
.personnel-form {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 16px;
  padding-bottom: 24px;
  border-bottom: 1px solid #d8dfe5;
}
.personnel-wide {
  grid-column: 1 / -1;
}
label {
  display: grid;
  gap: 6px;
  margin: 8px 0;
}
input,
select,
textarea {
  width: 100%;
  min-width: 0;
  box-sizing: border-box;
  padding: 9px;
  border: 1px solid #b8c4ce;
  border-radius: 4px;
  font: inherit;
}
button {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  padding: 9px 12px;
  cursor: pointer;
}
.personnel-columns {
  display: grid;
  grid-template-columns: minmax(190px, 1fr) minmax(0, 3fr);
  gap: 24px;
}
.personnel-row {
  width: 100%;
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  border: 0;
  border-bottom: 1px solid #d8dfe5;
  background: transparent;
  color: #183d48;
  text-align: left;
}
.personnel-detail {
  min-width: 0;
  padding-bottom: 20px;
}
.personnel-table {
  overflow-x: auto;
}
table {
  border-collapse: collapse;
  width: 100%;
  min-width: 560px;
  font-size: 13px;
}
th {
  white-space: nowrap;
}
td,
th {
  text-align: left;
  padding: 10px 5px;
  border-bottom: 1px solid #d8dfe5;
  overflow-wrap: anywhere;
}
code,
p {
  overflow-wrap: anywhere;
}
.personnel-error {
  color: #a32335;
}
.personnel-timeline {
  padding-left: 20px;
}
.personnel-timeline li {
  padding: 8px 0;
}
.personnel-grant {
  padding: 12px 0;
  border-top: 1px solid #d8dfe5;
}
@media (max-width: 760px) {
  .personnel-form,
  .personnel-columns {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
