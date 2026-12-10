import { computed, onScopeDispose, ref, watch } from 'vue';
import { ApiError } from './session';

export type LateReceiptRecord = {
  seat_id: string | null;
  order_id: string;
  item_id: string;
  batch_request_id: string | null;
  step_id: string | null;
  person_id: string | null;
  display_name: string | null;
  delivered_at: string | null;
  received_at: string;
};

export type ManualClosure = {
  reason: string;
  actor: string;
  closed_at: string;
  expected_seats: number;
  delivered_seats: number;
  unverified_seats: number;
  orders: string[];
  seats: {
    status: 'delivered' | 'unverified_at_closure';
    person_id: string | null;
    display_name: string | null;
    order_id: string | null;
    item_id: string;
    batch_request_id: string | null;
  }[];
  current_delivered_seats?: number;
  current_unverified_seats?: number;
  late_receipts?: LateReceiptRecord[];
};

export function manualClosureCounts(closure: ManualClosure, context: 'detail' | 'history' = 'detail'): string {
  const { delivered_seats, expected_seats, unverified_seats, current_delivered_seats, late_receipts } = closure;
  const history = context === 'history';
  const atClosure = `${delivered_seats}/${expected_seats}`;
  const counts = late_receipts?.length
    ? `结案时 ${atClosure}${history ? '' : ' 席'} · 目前已确认 ${current_delivered_seats ?? delivered_seats}/${expected_seats} 席`
    : `已交付 ${history ? atClosure : `${delivered_seats} / ${expected_seats}`} 席`;
  return history ? counts : `${counts} · 结案时未核实 ${unverified_seats} 席`;
}

type ManualClosureFields = {
  manually_closed?: boolean;
  manual_closure?: ManualClosure;
  can_manual_close?: boolean;
  can_check_late_receipts?: boolean;
  allocation_scope?: { available: boolean; reason?: string };
};

export function isProcurementClosed(record?: ManualClosureFields | null) {
  return Boolean(record?.manually_closed || record?.manual_closure || record?.allocation_scope?.reason === 'reconciliation_already_closed');
}

export const manualClosureLabel = '已人工结案';

export function useManualClosure<T extends ManualClosureFields & { id: string }>(
  record: () => T | null,
  identityKey: () => string,
  api: (path: string, init?: RequestInit) => Promise<T>,
) {
  const reason = ref(''), error = ref(''), pending = ref(false);
  const eligible = computed(() => record()?.can_manual_close === true && !isProcurementClosed(record()));
  let generation = 0;
  let attempt: { reason: string; key: string } | undefined;
  watch([() => record()?.id, identityKey, eligible], () => {
    generation++;
    reason.value = '';
    error.value = '';
    pending.value = false;
    attempt = undefined;
  }, { flush: 'sync' });
  onScopeDispose(() => { generation++; });

  async function submit() {
    const id = record()?.id;
    const text = reason.value.trim();
    if (!id || !eligible.value || pending.value || !text || text.length > 1000) return;
    const ticket = generation;
    pending.value = true;
    error.value = '';
    try {
      if (attempt?.reason !== text) {
        const key = globalThis.crypto.randomUUID?.() ?? Array.from(
          globalThis.crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, '0'),
        ).join('');
        attempt = { reason: text, key };
      }
      const detail = await api(`/v1/procurement/requests/${encodeURIComponent(id)}/manual-close`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'Idempotency-Key': attempt.key },
        body: JSON.stringify({ reason: text }),
      });
      if (ticket !== generation) return;
      if (detail.id !== id || !detail.manual_closure) throw new Error();
      attempt = undefined;
      return detail;
    } catch (e) {
      if (ticket !== generation) return;
      error.value = e instanceof ApiError && [401, 403, 404].includes(e.status)
        ? '当前无法对该申请结案，请刷新并核对权限。'
        : e instanceof ApiError && e.status === 409
          ? '申请状态已变化，暂无法确认结案，请刷新查看最新记录。'
          : '未能确认人工结案，请查看最新记录后重试。';
    } finally {
      if (ticket === generation) pending.value = false;
    }
  }
  return { eligible, reason, error, pending, submit };
}

export type BusinessType =
  "onboarding" | "offboarding" | "procurement" | "role_change";
export type Identity = {
  can_create?: boolean;
  can_authorize_recovery?: boolean;
  id: string;
  role: string;
  tenant: string;
  roles?: string[];
  department_id?: string | null;
  managed_departments?: string[];
  capabilities?: string[];
  approval_limit_cents?: number | null;
  can_review: boolean;
  can_execute: boolean;
  can_reconcile: boolean;
  can_resolve: boolean;
};
export type Approval = ManualClosureFields & {
  procurement_result?: any;
  business?: any;
  business_type?: string;
  corrections?: any[];
  workflow_version?: number;
  auto_execute?: boolean;
  current_gate?: string | null;
  gates?: {
    gate_id: string;
    ordinal: number;
    status: string;
    contract: any;
    contract_digest?: string;
    decision?: any;
  }[];
  candidate_ids?: string[];
  can_decide?: boolean;
  can_return_correction?: boolean;
  seat_refund_todo?: {
    pending_stops: number;
    pending_reviews: number;
  };
  waiting_reason?: string;
  related_rollbacks?: {
    request_id: string | null;
    status: string;
    confirmed_steps: {
      step_id: string;
      operation: string;
      status: string;
      receipt_key: string;
    }[];
  }[];
  summary?: {
    role?: string;
    employee_count?: number;
    repo_id?: string;
    project_id?: string;
  };
  id: string;
  status: string;
  requester: string;
  plan_hash: string;
  expires_at: string;
  expired: boolean;
  created_at?: string;
  decision?: {
    actor: string;
    decision: string;
    reason: string;
    decided_at: string;
  };
  snapshot?: any;
  followup?: {
    action: string;
    candidate_ids: string[];
    status: "qualified_contacts" | "pending_assignment";
  };
  business_changes?: {
    step_id: string;
    basis: "preview" | "receipt";
    status: string;
    field: string;
    label: string;
    before: string;
    after: string;
  }[];
  trace?: string[];
  next?: string[];
  interrupted?: boolean;
  recovery_needed?: boolean;
  report?: string;
  executable?: boolean;
  routing_status?: string;
  execution?: {
    status: string;
    steps?: any[];
    compensation_executed?: boolean;
    summary?: Record<string, string[]>;
    saga?: { status: string; group?: string; steps: any[] };
  };
};
export type OnboardingPersonnel = {
  person_id: string;
  display_name: string;
  username: string;
  job_role: string;
  employment_start: string;
  employment_end: string;
  status: string;
  version: number;
  confirmed_by?: string | null;
  confirmed_at?: string | null;
  department_id: string;
  repo_id?: string | null;
  project_id?: string | null;
  email_domain?: string | null;
  permission?: string | null;
  template_version?: number | null;
};
export type OnboardingContext = {
  continuation?: {
    correction_id: string;
    source_id: string;
    source_plan_hash: string;
    retained: Array<{ step_id: string; receipt_key: string }>;
    users: Record<string, string>;
    mailboxes: string[];
  };
  department_id: string;
  job_role: string;
  template_version: number;
  policy_version?: string;
  effective_at: string;
  access_expires_at: string;
  hr_records: Array<{
    person_id: string;
    version: number;
    confirmed_by?: string | null;
    confirmed_at?: string | null;
    employment_start?: string;
    employment_end?: string;
  }>;
};
export type PlanningInput = {
  auto_execute?: boolean;
  confirmed_plan_digest?: string;
  auto_confirmation?: string;
  text: string;
  followups?: string[];
  today: string;
  facts: Record<string, unknown>;
  target_person_ids?: string[];
  procurement?: Record<string, unknown>;
  memory?: Record<string, unknown>;
};
export const labels: Record<string, string> = {
  submitted: "提交待恢复",
  awaiting_approval: "待审批",
  approved_ready: "待办理",
  rejected: "未通过",
  clarify: "待补充信息",
  denied: "无申请权限",
  blocked: "申请被拦截",
  running: "办理中",
  retry_waiting: "等待自动重试",
  succeeded: "已完成",
  human_required: "需人工处理",
  compensation_required: "等待撤销已完成操作",
  retry_exhausted: "需人工处理",
  not_started: "尚未办理",
  partial_success: "部分完成",
  compensated: "已撤销 · 未完成",
  compensating: "正在撤销",
  compensation_waiting: "等待继续撤销",
  compensation_failed: "撤销未完成",
  failed: "办理失败",
  expired: "审批已过期",
  queued: "已批准 · 等待自动办理",
  scheduled: "等待计划生效时间",
  waiting_for_effective_at: "等待计划生效时间",
  onboarding_not_effective: "等待计划生效时间",
  pending_assignment: "等待指派合格审批人",
  cancelled: "已取消后续办理",
  stage_completed: "本阶段已完成 · 等待下一关",
  completed: "本阶段已完成",
  rollback_completed: "回滚已完成",
  rollback_awaiting_confirmation: "等待独立回滚确认",
  rollback_blocked: "回滚待核实",
  pending_verification: "回滚效果待核实",
  prepared: "回滚已准备",
  approved: "本关已批准",
  pending: "待审批",
  delivered: "交付已完成",
  partially_delivered: "部分席位已交付，需处理剩余分配",
  purchased_unassigned: "已购未分配，需处理席位交付",
  awaiting_purchase_or_reuse: "等待采购或复用许可",
  awaiting_refund: "等待退款批准与收据核对",
  manual_review_required: "需要人工审核，尚未确认退款",
  identity_mapped: "账号已关联到确认人员",
  returned_for_correction: "已退回补充，旧未执行授权停止",
  correction_submitted: "补正版本已提交，等待重新审批",
};
export const waitingReason = (reason?: string) =>
  ({
    awaiting_qualified_approver: "等待合格审批人作出决定",
    no_qualified_approver: "当前没有合格审批人，需要组织管理员指派",
    queued: "已批准，等待后台自动接续",
    running: "正在办理当前获准阶段",
    succeeded: "各阶段办理完成",
    rejected: "本关已拒绝，未批准步骤不会执行",
    cancelled: "已取消后续办理，已发生效果保留",
    stage_expired: "阶段授权已过期，后续办理停止",
    execution_authority_changed: "申请人或审批人的权限发生变化，后续办理停止",
    stage_authorization_inactive: "阶段授权已撤销或失效，后续办理停止",
    approval_plan_changed: "计划版本发生变化，需要重新确认",
    onboarding_hr_confirmation_required: "HR 人事确认已失效，办理暂停",
    onboarding_template_changed: "岗位模板已变化，需要重新核对",
    onboarding_not_effective: "未到计划生效时间，后台暂不办理",
    waiting_for_effective_at: "已批准，等待计划生效时间",
    effective_at_pending: "已批准，等待计划生效时间",
    stage_receipt_unconfirmed: "正在核对供应方收据，尚未确认实际结果",
    procurement_receipt_reconciliation_required:
      "原付款结果尚未确认，后台将按原执行键核对；核对前不得另行采购",
    onboarding_original_receipt_reconciliation_required:
      "原办理结果尚待核对，请联系当前有核对权限的处理人，确认原收据后补正",
    procurement_price_changed_requote_required:
      "未付款商品价格已变化，请取得新报价并重新确认和审批",
    procurement_quote_expired_requote_required:
      "未付款报价已过期，请重新报价；已付款事实保留",
    procurement_insufficient_funds:
      "当前余额不足以支付剩余待付款项，请由财务核对后办理",
    onboarding_continuation_resource_changed:
      "原权限或工单的当前归属变化，请核对原效果并重新规划",
    blocked: "办理被阻塞，需要核对授权与已发生效果",
    http_409: "供应方报告资源冲突；已成功步骤保留，请核对原收据后处理",
    stage_execution_failed:
      "本阶段未完成；请核对失败步骤和原收据，不要另建申请重办",
  })[reason ?? ""] ?? "请查看步骤结果与业务时间线，核对等待原因";
export const operations: Record<string, string> = {
  "identity.create_mailbox": "开通工作邮箱",
  "code.invite_member": "开通代码仓库权限",
  "money.bind_seat": "绑定软件席位",
  "ticket.assign_tickets": "批量分配工单",
  "identity.create_user": "创建员工账号",
  "identity.disable_user": "停用员工账号",
  "repo.invite_member": "开通代码仓库权限",
  "repo.add_member": "开通代码仓库权限",
  "repo.remove_member": "撤销仓库权限",
  "ticket.create": "创建入职验收工单",
  "ticket.create_ticket": "创建入职验收工单",
  "ticket.batch_assign": "分配工单",
  "money.create_order": "创建席位订单",
  "money.pay_order": "支付席位费用",
  "onboarding.confirm_personnel": "核验 HR 人事记录",
  "identity.soft_disable": "软封禁本次账号",
  "code.transfer_owner": "交接仓库职责",
  "ticket.transfer_assignee": "移交未结工单",
  "code.revoke_member": "撤销指定仓库权限",
  "code.adjust_permission": "调整岗位仓库权限",
  "code.grant_member": "新增目标岗位仓库权限",
  "code.restore_member": "按原收据恢复仓库权限",
  "money.unbind_seat": "解绑本次软件席位",
};
export const operationName = (value: string) => operations[value] ?? value;
export const risks: Record<string, string> = {
  low: "低",
  medium: "中",
  high: "高",
};
export const memorySources: Record<string, string> = {
  explicit: "本次填写",
  session: "会话资料",
  preference: "个人偏好",
  organization: "组织资料",
};
export const activeStatuses = [
  "running",
  "retry_waiting",
  "compensating",
  "compensation_waiting",
];
export const attentionStatuses = [
  "human_required",
  "compensation_required",
  "retry_exhausted",
  "partial_success",
  "compensated",
  "compensation_failed",
  "failed",
];
export function statusKey(item: Approval) {
  if (isProcurementClosed(item)) return 'manually_closed';
  if (item.workflow_version === 2) return item.status;
  return (
    item.execution?.status ??
    (item.expired && !item.decision ? "expired" : item.status)
  );
}
export function hasSeatRefundTodo(item: Approval) {
  return (
    !isProcurementClosed(item) &&
    ((item.seat_refund_todo?.pending_stops ?? 0) > 0 ||
      (item.seat_refund_todo?.pending_reviews ?? 0) > 0)
  );
}
export function displayStatus(item: Approval) {
  if (isProcurementClosed(item)) return manualClosureLabel;
  if (hasSeatRefundTodo(item)) {
    const stops = item.seat_refund_todo?.pending_stops ?? 0;
    const reviews = item.seat_refund_todo?.pending_reviews ?? 0;
    if (stops > 0 && reviews > 0) return "待退席核对与核定";
    return stops > 0 ? "待核对停用席位" : "待财务核定退款";
  }
  return labels[statusKey(item)] ?? statusKey(item);
}
export function statusTone(item: Approval) {
  if (hasSeatRefundTodo(item)) return "waiting";
  const status = statusKey(item);
  if (status === "succeeded") return "success";
  if (["rejected", "expired", ...attentionStatuses].includes(status))
    return "attention";
  if (status === "awaiting_approval") return "waiting";
  return "progress";
}
export function requestTitle(item: Approval) {
  if (item.business?.title) return item.business.title;
  if (item.business_type && item.business_type !== "onboarding") {
    const titles: Record<string, string> = {
      procurement: "软件席位采购",
      refund: "采购退款",
      offboarding: "离职交接",
      role_change: "转岗调权",
      expiry: "临时权限到期回收",
    };
    if (titles[item.business_type]) return titles[item.business_type];
  }
  if (item.snapshot?.procurement)
    return item.snapshot.procurement.refund ? "采购退款" : "软件席位采购";
  const lifecycle = item.snapshot?.lifecycle;
  if (lifecycle) {
    const business =
      (
        {
          role_change: "转岗调权",
          offboarding: "离职交接",
          expiry: "临时权限到期回收",
        } as Record<string, string>
      )[lifecycle.mode] || "权限与职责办理";
    return `${business}${lifecycle.undo_request_id ? " · 最小差异恢复" : ""}`;
  }
  const facts = item.snapshot?.facts;
  const count =
    item.summary?.employee_count ?? facts?.employees?.length ?? facts?.quantity;
  return [
    item.summary?.role ?? facts?.role,
    count ? `${count} 人入职办理` : "员工入职办理",
  ]
    .filter(Boolean)
    .join(" · ");
}
export function stageName(item: Approval, id?: string | null) {
  if (item.snapshot?.procurement) {
    const names: Record<string, string> = {
      procurement: "主管业务确认",
      finance: item.snapshot.procurement.refund
        ? "独立财务退款批准"
        : "独立财务付款批准",
    };
    if (names[id ?? ""]) return names[id ?? ""];
  }
  const lifecycle = item.snapshot?.lifecycle;
  if (lifecycle) {
    const names: Record<string, string> = {
      foundation: "职责交接确认",
      access: lifecycle.undo_request_id
        ? "最小差异恢复确认"
        : lifecycle.mode === "role_change"
          ? "源岗位权限处理确认"
          : "权限回收确认",
      new_access: "目标部门新增权限确认",
      finance: "席位解绑确认",
      identity: "账号停用确认",
    };
    if (names[id ?? ""]) return names[id ?? ""];
  }
  return (
    (
      {
        hr: "HR 人事确认",
        hr_confirmation: "HR 人事确认",
        foundation: "基础资源确认",
        access: "访问权限确认",
        security: "高危权限确认",
      } as Record<string, string>
    )[id ?? ""] || (id ? id : "已结束")
  );
}
export function nextAction(item: Approval, identity?: Identity | null) {
  const status = statusKey(item);
  if (status === 'manually_closed') return '原办理结果保留，后续办理已停止。';
  if (hasSeatRefundTodo(item)) {
    const stops = item.seat_refund_todo?.pending_stops ?? 0;
    const reviews = item.seat_refund_todo?.pending_reviews ?? 0;
    if (stops > 0 && reviews > 0)
      return `打开详情核对停用席位（${stops} 席）并在线核定退款金额（${reviews} 笔）。`;
    return stops > 0
      ? `打开详情核对停用席位（${stops} 席）并提交停用审批。`
      : `打开详情在线核定退款金额（${reviews} 笔）。`;
  }
  if (item.workflow_version === 2) {
    if (status === "pending_assignment")
      return "当前关口没有合格审批人，流程保持阻塞，请联系组织管理员指派。";
    if (["queued", "running"].includes(status))
      return "服务端将自动继续当前获准阶段，无需点击开始办理。";
    if (["rejected", "cancelled", "blocked", "expired"].includes(status))
      return "后续办理已停止；已发生效果保留，请核对各步骤和业务时间线。";
    if (status === "awaiting_approval")
      return `等待合格审批人完成${item.business?.approval?.semantics || stageName(item, item.current_gate)}。候选处理人（尚未指派）：${item.candidate_ids?.join("、") || "待指派"}。`;
  }
  if (item.recovery_needed) return "提交进度需要恢复，请打开详情继续。";
  if (status === "expired") return "审批期限已过，请重新填写并提交申请。";
  if (status === "rejected") return "请查看审批意见，修改后重新申请。";
  if (status === "succeeded") return "办理已完成，可查看各项结果。";
  if (attentionStatuses.includes(status))
    return "请由有权限的处理人核对实际结果，避免重复申请。";
  if (activeStatuses.includes(status))
    return "正在处理，请查看办理进度和后台状态。";
  if (status === "approved_ready")
    return identity?.can_execute
      ? "审批已通过，请核对后开始办理。"
      : "审批已通过，等待有办理权限的同事执行。";
  if (status === "awaiting_approval")
    return identity?.can_review && item.requester !== identity.id
      ? "请核对申请内容、影响范围和制度依据。"
      : "等待另一位有权限的主管审批，你可以稍后查看进度。";
  return "打开详情查看最新处理记录。";
}
export const fmt = (value?: string | null) =>
  value
    ? new Date(value).toLocaleString("zh-CN", {
        timeZone: "Asia/Shanghai",
        year: "numeric",
        month: "2-digit",
        day: "2-digit",
        hour: "2-digit",
        minute: "2-digit",
      })
    : "—";
export const localToday = () =>
  new Intl.DateTimeFormat("sv-SE", { timeZone: "Asia/Shanghai" }).format(
    new Date(),
  );
export const roleName = (role: string) =>
  ({
    admin: "管理员",
    manager: "主管",
    team_lead: "主管",
    employee: "员工",
    intern: "实习生",
    hr: "人事专员",
    finance: "财务专员",
    security_admin: "安全管理员",
    system_executor: "受限执行服务",
  })[role] ?? "成员";
