<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref, shallowRef, watch } from "vue";
import MemoryPanel from "./MemoryPanel.vue";
import AssetInventoryPanel from "./AssetInventoryPanel.vue";
import PersonnelPanel from "./PersonnelPanel.vue";
import ProcurementPanel from "./ProcurementPanel.vue";
import RequestForm from "./RequestForm.vue";
import ConversationPanel from "./ConversationPanel.vue";
import ReconciliationPanel from "./ReconciliationPanel.vue";
import RequestDetail from "./RequestDetail.vue";
import UiIcon from "./UiIcon.vue";
import FieldErrors from "./FieldErrors.vue";
import AssistantConversation from "./AssistantConversation.vue";
import {
  parseRoute,
  routeHash,
  viewOf,
  readView,
  saveView,
  type InterfaceView,
} from "./workspace-route";
import { ApiError, token } from "./session";
import { assistantErrorMessage, safeValidationIssues } from "./assistantErrors";
import { capabilities } from "./session";
import type { WorkspaceCapabilities } from "./workspace-capabilities";
import {
  activeStatuses,
  attentionStatuses,
  displayStatus,
  hasSeatRefundTodo,
  isProcurementClosed,
  statusKey,
  statusTone,
  requestTitle,
  nextAction,
  fmt,
  roleName,
  type Approval,
  type BusinessType,
  type Identity,
  type PlanningInput,
} from "./workflow";

const tokenInput = ref("");
const credentialInput = ref<HTMLInputElement | null>(null);
const identity = ref<Identity | null>(null);
// 后端是 fail-closed：身份接口未明确返回 can_create 时按无权限处理，
// 不能因为"角色名看起来像管理员"就放开提交入口。
const canCreate = computed(
  () =>
    identity.value?.can_create === true &&
    capabilities.value.businesses?.onboarding.can_start === true &&
    capabilities.value.businesses?.onboarding.can_read_candidates === true,
);
const items = ref<Approval[]>([]),
  selected = ref<Approval | null>(null);
const error = ref(""),
  notice = ref(""),
  busy = ref(false),
  reason = ref("");
const backgroundState = ref(""),
  memorySelection = ref<Record<string, unknown>>();
const deniedEvents = ref<{ id: string; actor: string; tenant: string; credential: string }>();
let eventReadGeneration = 0;
const eventAccessDenied = computed(() =>
  deniedEvents.value?.id === selected.value?.id &&
  deniedEvents.value?.actor === identity.value?.id &&
  deniedEvents.value?.tenant === identity.value?.tenant &&
  deniedEvents.value?.credential === token.value,
);
function resetEventAccess() {
  eventReadGeneration++;
  deniedEvents.value = undefined;
}
const questions = ref<string[]>([]),
  formKey = ref(0);
const entryMode = ref("conversation");
// 员工四类入口：入职资源、离职、采购、权限变更。业务类型在提交前显式选择，
// 切换时清空表单和旧预览，避免把入职事实带进离职/采购规划器。
const businessType = ref<BusinessType>("onboarding");
const submissionResult = ref<any>();
const linkedProcurement = /^procurement\/([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})$/i;
function parseAppRoute(hash: string) {
  const workspace = hash.replace(/^#\/workspace\//, "");
  return linkedProcurement.test(workspace) ? workspace : parseRoute(hash);
}
const route = ref(parseAppRoute(location.hash));
const procurementConversationId = computed(() => linkedProcurement.exec(route.value)?.[1]);
const interfaceView = computed(() => viewOf(route.value));
const revalidating = ref(false);
// 办事助手把会话列表渲染进侧栏的这个挂载点；切到工作台时隐藏。
const assistantSide = ref<HTMLElement | null>(null);
let connecting = false;
let explicitEntry = !!location.hash;
const dutyNames: Record<string, string> = {
  employee: "我的事项",
  manager: "主管审批",
  hr: "人事职责",
  finance: "财务职责",
  security: "安全职责",
  operations: "运营职责",
};
const dutyTitle = computed(
  () => dutyNames[dutyFilter.value || capabilities.value.views?.duty || "employee"],
);
const dutyFilter = ref('');
const duties = computed(() => capabilities.value.views?.duties || [capabilities.value.views?.duty || 'employee']);
const matchesDuty = (item: Approval) => {
  if (!capabilities.value.views) return true;
  const duty = dutyFilter.value || capabilities.value.views?.duty || 'employee';
  const kind = item.business?.business_type || item.business_type;
  if (duty === 'employee') return item.requester === identity.value?.id;
  if (duty === 'finance') return ['procurement', 'refund', 'onboarding_procurement'].includes(kind || '') || !!item.summary && 'total_cents' in item.summary;
  if (duty === 'hr') return ['onboarding', 'onboarding_procurement', 'offboarding', 'role_change', 'temporary_access'].includes(kind || '');
  if (duty === 'security') return kind !== 'procurement' && kind !== 'refund';
  return true;
};
const moduleAllowed = computed(() => {
  const page = route.value.split("/")[0];
  if (page === "assets")
    return !!capabilities.value.readable_inventory_systems?.length;
  if (page === "personnel")
    return capabilities.value.can_read_personnel === true;
  if (page === 'finance') return capabilities.value.can_read_ledger === true;
  if (page === 'rules') return capabilities.value.can_manage_threshold === true;
  if (page === "procurement")
    return (
      capabilities.value.businesses?.procurement.can_start === true ||
      capabilities.value.can_read_ledger === true ||
      capabilities.value.can_manage_threshold === true
    );
  return true;
});
const listOrigin = ref("requests");
const query = ref(""),
  filter = ref("all");
const lastUpdated = ref(""),
  listLoaded = ref(false);
type FormCreation = { body: string; key: string; correctionId?: string };
const unresolvedFormCreation = shallowRef<FormCreation>();
let creationAttempt: { body: string; key: string } | null = null;
const correctionIntent = ref<any>(null);
const fieldIssues = ref<{ loc: (string | number)[]; msg: string }[]>([]);
const procurementHandoff = ref<{ purpose?: string }>({});
function resumeCorrection(entry: any) {
  correctionIntent.value = entry;
  creationAttempt = null;
  formKey.value++;
  submissionResult.value = undefined;
  questions.value = [];
  businessType.value =
    entry.business_type === "refund" ? "procurement" : entry.business_type;
  entryMode.value = "form";
  if (["offboarding", "role_change"].includes(entry.business_type))
    personnelMode.value = entry.business_type;
  navigate(
    ["procurement", "refund"].includes(entry.business_type)
      ? "procurement"
      : entry.business_type === "onboarding"
        ? "new"
        : "personnel",
  );
  notice.value = "请补充所需资料并重新核对；原签字不沿用。";
}
let decisionAttempt: { body: string; key: string } | null = null;
let cancellationAttempt: { body: string; key: string } | null = null;
let timer: ReturnType<typeof setInterval> | undefined;
let sessionGeneration = 0;
let revalidationGeneration = 0;
const assistantEntryEpoch = ref(0);
let silentAssistantHandoff: { page: string; sameActor: () => boolean } | undefined;
const capabilitiesState = ref<"idle" | "loading" | "ready" | "error">("idle");
const capabilitiesError = ref("");
type CapabilityRequest = {
  controller: AbortController;
  silent: boolean;
};
let activeCapabilitiesRequest: CapabilityRequest | undefined;
const detachedSilentCapabilities = new Set<CapabilityRequest>();

function cancelActiveCapabilitiesRequest() {
  const request = activeCapabilitiesRequest;
  activeCapabilitiesRequest = undefined;
  request?.controller.abort();
}

function cancelAllCapabilitiesRequests() {
  cancelActiveCapabilitiesRequest();
  for (const request of detachedSilentCapabilities) request.controller.abort();
  detachedSilentCapabilities.clear();
}

function detachSilentCapabilitiesForHandoff(handoff?: NonNullable<typeof silentAssistantHandoff>) {
  const request = activeCapabilitiesRequest;
  if (handoff?.sameActor() && request?.silent) {
    activeCapabilitiesRequest = undefined;
    detachedSilentCapabilities.add(request);
    return;
  }
  cancelActiveCapabilitiesRequest();
}

function isAbortError(error: unknown) {
  return (
    typeof error === "object" &&
    error !== null &&
    "name" in error &&
    error.name === "AbortError"
  );
}
const myItems = computed(() =>
  items.value.filter((item) => item.requester === identity.value?.id),
);
const reviewItems = computed(() =>
  items.value.filter(
    (item) =>
      hasSeatRefundTodo(item) ||
      (identity.value?.can_review &&
        item.requester !== identity.value.id &&
        statusKey(item) === "awaiting_approval" &&
        (item.workflow_version === 2 ? item.can_decide === true : item.can_decide !== false) &&
        !item.decision),
  ),
);
const attentionItems = computed(() =>
  items.value.filter(
    (item) =>
      !isProcurementClosed(item) && (attentionStatuses.includes(statusKey(item)) || item.recovery_needed),
  ),
);
const readyItems = computed(() =>
  items.value.filter((item) => statusKey(item) === "approved_ready"),
);
const minePending = computed(
  () =>
    myItems.value.filter((item) => statusKey(item) === "awaiting_approval")
      .length,
);
const mineActive = computed(
  () =>
    myItems.value.filter((item) => activeStatuses.includes(statusKey(item)))
      .length,
);
const mineCompleted = computed(
  () => myItems.value.filter((item) => statusKey(item) === "succeeded").length,
);
const titles: Record<string, string> = {
  assistant: "办事助手",
  home: "首页",
  requests: "我的事项",
  reviews: "待我审批",
  attention: "需关注",
  new: "发起申请",
  settings: "个人设置",
  help: "使用帮助",
  ready: "待办理",
  assets: "资产盘点",
  personnel: "人员变动",
  procurement: "软件采购",
  finance: '财务账务',
  rules: '规则配置',
};
const pageTitle = computed(() =>
  route.value.startsWith("request/")
    ? "申请详情"
    : route.value.startsWith("assistant/")
      ? "办事助手"
      : (titles[route.value] ?? "首页"),
);
const listPage = computed(() =>
  ["home", "requests", "reviews", "attention", "ready"].includes(route.value),
);
const sourceItems = computed(() =>
  route.value === "requests"
    ? myItems.value
    : route.value === "reviews"
      ? reviewItems.value
      : route.value === "attention"
        ? attentionItems.value
        : route.value === "ready"
          ? readyItems.value
          : capabilities.value.views?.workspace_scope === "self"
            ? myItems.value
            : items.value,
);
const filteredItems = computed(() =>
  sourceItems.value.filter((item) => {
    if (route.value === 'home' && !matchesDuty(item)) return false;
    const status = statusKey(item);
    const matchesStatus =
      filter.value === "all" ||
      (filter.value === "active"
        ? activeStatuses.includes(status)
        : filter.value === "attention"
          ? attentionStatuses.includes(status)
          : filter.value === "closed"
            ? ["rejected", "expired", "manually_closed"].includes(status)
            : filter.value === "awaiting_approval" && route.value === "reviews" && hasSeatRefundTodo(item)
              ? true
              : status === filter.value);
    const text = [
      requestTitle(item),
      item.requester,
      item.id,
      item.snapshot?.facts?.repo_id,
      item.snapshot?.facts?.project_id,
      item.summary?.repo_id,
      item.summary?.project_id,
    ]
      .join(" ")
      .toLowerCase();
    return matchesStatus && text.includes(query.value.trim().toLowerCase());
  }),
);
const visibleItems = computed(() =>
  route.value === "home" && !query.value && filter.value === "all"
    ? [...filteredItems.value].sort((a, b) => Number(!!b.can_decide || hasSeatRefundTodo(b)) - Number(!!a.can_decide || hasSeatRefundTodo(a)) || Number(attentionStatuses.includes(statusKey(b))) - Number(attentionStatuses.includes(statusKey(a)))).slice(0, 6)
    : filteredItems.value,
);
const dateLabel = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai",
  month: "long",
  day: "numeric",
  weekday: "long",
}).format(new Date());
async function api(path: string, init: RequestInit = {}, entryCurrent?: (requireHash?: boolean) => boolean) {
  if (entryCurrent && !entryCurrent()) throw new Error("会话已变化，请重新读取当前数据。");
  const requestRoute = route.value;
  const requestToken = token.value;
  const requestSession = sessionGeneration;
  const eventGeneration = eventReadGeneration;
  let response: Response;
  try {
    response = await fetch(
      path.startsWith("/v1/") ? path : "/v1/approval-requests" + path,
      {
        ...init,
        headers: {
          Authorization: "Bearer " + requestToken,
          "Content-Type": "application/json",
          ...init.headers,
        },
      },
    );
  } catch (e) {
    if (isAbortError(e) || init.signal?.aborted) throw e;
    throw new Error("网络连接失败，请检查网络后核对原操作结果。");
  }
  init.signal?.throwIfAborted();
  let body: any = null;
  let validJson = true;
  try {
    body = await response.json();
  } catch (e) {
    if (isAbortError(e) || init.signal?.aborted) throw e;
    validJson = false;
  }
  init.signal?.throwIfAborted();
  // A successful receipt may arrive before hashchange is delivered; the next
  // write and the select handler still require the original live hash.
  if ((entryCurrent ? !entryCurrent(!response.ok) : requestSession !== sessionGeneration) || requestToken !== token.value) {
    throw new Error("会话已变化，请重新读取当前数据。");
  }
  if (!response.ok) {
    const detail = body && typeof body === "object" ? body.detail : undefined;
    const recovery =
      body &&
      typeof body === "object" &&
      typeof body.recovery === "object" &&
      body.recovery !== null
        ? body.recovery
        : undefined;
    const currentVersion =
      typeof body?.current_version === "number"
        ? body.current_version
        : typeof recovery?.current_version === "number"
          ? recovery.current_version
          : undefined;
    const currentRevision =
      typeof body?.current_revision === "number" || body?.current_revision === null
        ? body.current_revision
        : typeof recovery?.current_revision === "number" ||
            recovery?.current_revision === null
          ? recovery.current_revision
          : undefined;
    if (
      response.status === 401 ||
      (response.status === 403 && detail === "subject_inactive")
    ) {
      sessionGeneration++;
      cancelAllCapabilitiesRequests();
      capabilitiesState.value = "error";
      selected.value = null;
      items.value = [];
      identity.value = null;
      token.value = "";
      capabilities.value = {};
      correctionIntent.value = null;
      personnelHandoff.value = {};
      procurementHandoff.value = {};
      memorySelection.value = undefined;
      submissionResult.value = undefined;
      questions.value = [];
      reason.value = "";
      backgroundState.value = "";
      creationAttempt = null;
      unresolvedFormCreation.value = undefined;
      resetEventAccess();
      capabilitiesError.value = "";
      decisionAttempt = null;
      cancellationAttempt = null;
      fieldIssues.value = [];
      formKey.value++;
      explicitEntry = false;
      route.value = "home";
      history.replaceState(null, "", location.pathname);
    }
    // A resource-scope revocation is not a session revocation.  Do not keep
    // rendering the old detail or its approval controls while preserving the
    // rest of the user's session.
    if (response.status === 403 && selected.value) {
      const id = selected.value.id;
      const detailPath = `/v1/approval-requests/${id}`;
      if (/^\/v1\/approval-requests\/[^/]+\/events(?:\?|$)/.test(path)) {
        const actor = identity.value;
        if (
          path.split("?")[0] === detailPath + "/events" &&
          actor && eventGeneration === eventReadGeneration &&
          requestRoute === `request/${id}` && route.value === requestRoute &&
          parseAppRoute(location.hash) === requestRoute && !eventAccessDenied.value
        ) {
          // Event visibility and detail visibility are independently authorized.
          const deniedGeneration = ++eventReadGeneration;
          deniedEvents.value = { id, actor: actor.id, tenant: actor.tenant, credential: requestToken };
          selected.value = null;
          try {
            const detail = await api(detailPath);
            if (
              requestSession === sessionGeneration && deniedGeneration === eventReadGeneration &&
              route.value === requestRoute && parseAppRoute(location.hash) === requestRoute &&
              detail.id === id
            ) selected.value = detail;
          } catch {
            // The detail remains cleared if this read is also denied.
          }
        }
      } else if (
        requestRoute === route.value && (
          path === detailPath ||
          path === `/${id}` ||
          ["out_of_department_scope", "approval_not_found", "request_not_found"].includes(detail)
        )
      ) {
        selected.value = null;
      }
    }
    const issues = response.status === 422 && Array.isArray(detail) ? safeValidationIssues(detail) : [];
    if (issues.length && requestRoute === route.value) fieldIssues.value = issues;
    const code = typeof detail === "string" ? detail : undefined;
    throw new ApiError(
      issues.length ? issues.map(issue => issue.msg).join(" ") : assistantErrorMessage(code, response.status),
      response.status,
      code,
      recovery,
      currentVersion,
      currentRevision,
    );
  }
  if (!validJson) {
    throw new Error("服务暂时没有返回有效结果，请稍后重试。");
  }
  return body;
}
type RunState = { id: number; silent: boolean };
let activeRunId = 0;
let activeRun: RunState | undefined;
let pendingSeatRefundRefresh: number | undefined;
function releaseSilentRun() {
  if (!activeRun?.silent) return;
  activeRun = undefined;
  busy.value = false;
}
async function run(action: () => Promise<void>, silent = false) {
  if (busy.value) return;
  const revalidation = revalidationGeneration;
  const run: RunState = { id: ++activeRunId, silent };
  activeRun = run;
  busy.value = true;
  if (!silent) {
    error.value = "";
    notice.value = "";
  }
  try {
    await action();
  } catch (e) {
    // A detached background read must not surface an error after a handoff.
    if (activeRun?.id === run.id && (!silent || revalidation === revalidationGeneration))
      error.value = e instanceof Error ? e.message : "请求失败，请稍后重试。";
  } finally {
    // A handoff may already have installed a new foreground run.
    if (activeRun?.id === run.id) {
      activeRun = undefined;
      busy.value = false;
      flushSeatRefundRefresh();
    }
  }
}
async function refresh(options: { silent?: boolean; retryEvents?: boolean } = {}) {
  const { silent = false } = options;
  const revalidation = revalidationGeneration;
  let current = sessionGeneration;
  const latestIdentity = await api("/identity");
  if (current !== sessionGeneration || !identity.value) return;
  if (JSON.stringify(identity.value) !== JSON.stringify(latestIdentity)) {
    if (identity.value.id !== latestIdentity.id || identity.value.tenant !== latestIdentity.tenant) {
      assistantEntryEpoch.value++;
      cancelAllCapabilitiesRequests();
      unresolvedFormCreation.value = undefined;
      resetEventAccess();
      capabilitiesError.value = "";
    }
    current = ++sessionGeneration;
    selected.value = null;
    items.value = [];
    capabilities.value = {};
    dutyFilter.value = '';
    formKey.value++;
  }
  identity.value = latestIdentity;
  if ((await loadCapabilities({ silent })) === null) return;
  // Capability changes may legitimately advance sessionGeneration; an old
  // page check must still stop before reading the list with another login.
  if (!identity.value || revalidation !== revalidationGeneration) return;
  current = sessionGeneration;
  const result = await api("");
  if (current !== sessionGeneration) return;
  items.value = result.items;
  listLoaded.value = true;
  lastUpdated.value = new Date().toLocaleTimeString("zh-CN", {
    timeZone: "Asia/Shanghai",
    hour: "2-digit",
    minute: "2-digit",
  });
  if (route.value.startsWith("request/")) {
    const id = route.value.slice(8);
    const eventGeneration = eventReadGeneration;
    try {
      const detail = await api("/" + id);
      if (
        current === sessionGeneration && eventGeneration === eventReadGeneration &&
        route.value === "request/" + id &&
        (!selected.value || selected.value.id === id)
      ) {
        if (options.retryEvents) resetEventAccess();
        selected.value = detail;
      }
    } catch (e) {
      // api() clears a scope-revoked detail.  Keep the list usable and do not
      // reattach the stale object after a failed refresh.
      if (
        current === sessionGeneration &&
        selected.value?.id === id &&
        e instanceof ApiError &&
        [401, 403, 404].includes(e.status)
      )
        selected.value = null;
      else throw e;
    }
  }
}
function navigate(page: string, assistantHandoff = false) {
  if (busy.value && !assistantHandoff) return;
  route.value = page;
  fieldIssues.value = [];
  query.value = "";
  filter.value = "all";
  error.value = "";
  notice.value = "";
  location.hash = routeHash(page);
  void focusPage();
}
const assistantSource = computed(() => {
  const source = route.value;
  const sourceForm = formKeyForAssistant.value;
  const credential = token.value;
  const actorId = identity.value?.id;
  const tenant = identity.value?.tenant;
  const sameActor = () =>
    !!actorId && token.value === credential &&
    actorId === identity.value?.id && tenant === identity.value?.tenant;
  const isCurrent = (requireHash = true) =>
    !revalidating.value && sameActor() && source === route.value &&
    sourceForm === formKeyForAssistant.value && (!requireHash || location.hash === routeHash(source));
  return { source, sameActor, isCurrent };
});
const formKeyForAssistant = computed(() => route.value === "assistant" ? assistantEntryEpoch.value : formKey.value);
const assistantEntryApi = computed(() => {
  const { isCurrent } = assistantSource.value;
  return (path: string, init?: RequestInit) => api(path, init, isCurrent);
});
const selectAssistantConversation = computed(() => {
  const { source, sameActor, isCurrent } = assistantSource.value;
  return (id: string) => {
    if (!isCurrent()) return;
    const page = id ? `assistant/${id}` : "assistant";
    // Commit the entry handoff before revalidation; confirm the same actor before reading the thread.
    const handoff = !!id && source === "assistant";
    if (handoff) {
      silentAssistantHandoff = { page, sameActor };
      releaseSilentRun();
    }
    navigate(page, handoff);
  };
});
async function focusPage() {
  await nextTick();
  const content = document.getElementById("main-content");
  content?.focus({ preventScroll: true });
  content?.scrollIntoView?.({ block: "start" });
}
async function syncRoute() {
  const next = parseAppRoute(location.hash);
  if (location.hash !== routeHash(next))
    history.replaceState(null, "", routeHash(next));
  route.value = next;
}
async function revalidatePage(
  handoff?: NonNullable<typeof silentAssistantHandoff>,
  memoryFromSettings = false,
) {
  if (!identity.value || connecting) return;
  const revalidation = ++revalidationGeneration;
  const session = ++sessionGeneration;
  const previousCapabilities = capabilities.value;
  const chosenMemory = memoryFromSettings ? memorySelection.value : undefined;
  assistantEntryEpoch.value++;
  detachSilentCapabilitiesForHandoff(handoff);
  resetEventAccess();
  capabilitiesState.value = "loading";
  revalidating.value = true;
  selected.value = null;
  items.value = [];
  listLoaded.value = false;
  capabilities.value = {};
  memorySelection.value = undefined;
  submissionResult.value = undefined;
  formKey.value++;
  try {
    await refresh({ silent: false });
    if (revalidation === revalidationGeneration && identity.value) {
      if (
        chosenMemory &&
        session === sessionGeneration &&
        canCreate.value &&
        JSON.stringify(previousCapabilities) === JSON.stringify(capabilities.value)
      ) {
        memorySelection.value = chosenMemory;
      }
      saveView(identity.value.tenant, identity.value.id, interfaceView.value);
    }
  } catch (e: any) {
    if (revalidation === revalidationGeneration) {
      if (capabilitiesState.value === "loading" && !activeCapabilitiesRequest)
        capabilitiesState.value = "error";
      error.value = e.message;
    }
  } finally {
    if (revalidation === revalidationGeneration) {
      // The target was chosen before the silent refresh's identity check.
      // Never mount that thread under a different actor discovered here.
      if (handoff && identity.value && !handoff.sameActor() && route.value === handoff.page) {
        if (parseAppRoute(location.hash) === handoff.page) {
          route.value = "assistant";
          location.replace(routeHash("assistant"));
        } else {
          void syncRoute();
        }
      }
      revalidating.value = false;
    }
  }
}
function switchInterface(view: InterfaceView) {
  if (busy.value || revalidating.value) return;
  navigate(view === "assistant" ? "assistant" : "home");
}
function connect() {
  void run(async () => {
    connecting = true;
    revalidationGeneration++;
    revalidating.value = true;
    const current = ++sessionGeneration;
    cancelAllCapabilitiesRequests();
    try {
      token.value = tokenInput.value.trim();
      identity.value = null;
      capabilities.value = {};
      items.value = [];
      selected.value = null;
      listLoaded.value = false;
      const result = await api("/identity");
      if (current !== sessionGeneration) return;
      const initialCapabilities = await loadCapabilities({
        throwOnError: true,
        commit: false,
      });
      if (current !== sessionGeneration) return;
      if (!initialCapabilities) {
        // An aborted login never commits its provisional credential.
        token.value = "";
        return;
      }
      if (!explicitEntry) {
        const view =
          readView(result.tenant, result.id) ||
          initialCapabilities.recommended_view ||
          "workspace";
        route.value = view === "assistant" ? "assistant" : "home";
      }
      history.replaceState(null, "", routeHash(route.value));
      const initialList = await api("");
      if (current !== sessionGeneration) return;
      let initialSelected: Approval | null = null;
      if (route.value.startsWith("request/")) {
        const id = route.value.slice(8);
        try {
          initialSelected = await api("/" + id);
        } catch (e) {
          if (!(e instanceof ApiError) || ![401, 403, 404].includes(e.status))
            throw e;
        }
        if (current !== sessionGeneration) return;
      }
      identity.value = result;
      capabilities.value = initialCapabilities;
      items.value = initialList.items;
      selected.value = initialSelected;
      listLoaded.value = true;
      lastUpdated.value = new Date().toLocaleTimeString("zh-CN", {
        timeZone: "Asia/Shanghai",
        hour: "2-digit",
        minute: "2-digit",
      });
      tokenInput.value = "";
      saveView(result.tenant, result.id, interfaceView.value);
      capabilitiesState.value = "ready";
    } catch (e) {
      // Login is atomic: identity/capabilities/list data stay private until every
      // initial request succeeds. Always clear the token on a failed attempt.
      sessionGeneration++;
      capabilitiesState.value = "error";
      token.value = "";
      identity.value = null;
      capabilities.value = {};
      items.value = [];
      selected.value = null;
      listLoaded.value = false;
      lastUpdated.value = "";
      throw e;
    } finally {
      connecting = false;
      revalidating.value = false;
    }
  });
}
async function loadCapabilities(
  options: { throwOnError?: boolean; commit?: boolean; silent?: boolean } = {},
): Promise<WorkspaceCapabilities | null | undefined> {
  // 入口可见性以服务端策略判定为准；失败时保持空对象，按"没有职责入口"处理，
  // 不根据角色名本地推断财务/人事/安全职责。
  const { throwOnError = false, commit = true, silent = false } = options;
  cancelActiveCapabilitiesRequest();
  const request: CapabilityRequest = { controller: new AbortController(), silent };
  const { signal } = request.controller;
  activeCapabilitiesRequest = request;
  const previousState = capabilitiesState.value;
  capabilitiesState.value = "loading";
  const current = sessionGeneration;
  try {
    const result: WorkspaceCapabilities = await api("/v1/workspace/capabilities", {
      signal,
    });
    if (activeCapabilitiesRequest !== request || current !== sessionGeneration) return null;
    if (commit) {
      if (JSON.stringify(capabilities.value) !== JSON.stringify(result)) {
        if (capabilities.value.schema_version) sessionGeneration++;
        selected.value = null;
        items.value = [];
        dutyFilter.value = '';
        memorySelection.value = undefined;
        submissionResult.value = undefined;
        formKey.value++;
      }
      capabilities.value = result;
      capabilitiesError.value = "";
      capabilitiesState.value = "ready";
    }
    return result;
  } catch (e) {
    // api() revokes the session and aborts all handles, including its own.
    if (throwOnError && e instanceof ApiError &&
        (e.status === 401 || (e.status === 403 && e.code === "subject_inactive"))) throw e;
    if (activeCapabilitiesRequest !== request || current !== sessionGeneration) return null;
    if (isAbortError(e)) {
      capabilitiesState.value = commit ? previousState : "idle";
      return null;
    }
    if (throwOnError) throw e;
    if (commit) {
      if (capabilities.value.schema_version) sessionGeneration++;
      capabilities.value = {};
      selected.value = null;
      items.value = [];
      formKey.value++;
      capabilitiesState.value = "error";
      capabilitiesError.value = `无法核对当前账号的工作台权限：${e instanceof Error ? e.message : "服务暂不可用"}`;
    }
    return undefined;
  } finally {
    if (activeCapabilitiesRequest === request) activeCapabilitiesRequest = undefined;
    detachedSilentCapabilities.delete(request);
  }
}
const businessTypes: { id: BusinessType; label: string; hint: string }[] = [
  {
    id: "onboarding",
    label: "入职资源",
    hint: "账号、邮箱、代码权限与席位",
  },
  { id: "offboarding", label: "离职交接", hint: "盘点、交接与权限回收" },
  { id: "procurement", label: "采购", hint: "软件席位、报价与付款" },
  { id: "role_change", label: "权限变更", hint: "转岗、调权与临时授权" },
];
const entryRoute: Record<BusinessType, string> = {
  onboarding: "new",
  offboarding: "personnel",
  procurement: "procurement",
  role_change: "personnel",
};
function canEnter(type: BusinessType) {
  return capabilities.value.businesses?.[type]?.can_start === true;
}
function selectBusiness(type: BusinessType) {
  if (busy.value || !canEnter(type)) return;
  correctionIntent.value = null;
  businessType.value = type;
  // 切换业务必须丢弃旧输入与旧预览：离职/采购/调权各自由自己的表单和规划器处理，
  // 不能把入职事实提交给另一个业务。
  submissionResult.value = undefined;
  questions.value = [];
  error.value = "";
  notice.value = "";
  creationAttempt = null;
  formKey.value++;
  entryMode.value = "form";
  personnelHandoff.value = {};
  procurementHandoff.value = {};
  navigate(entryRoute[type]);
  if (type === "offboarding" || type === "role_change")
    personnelMode.value = type;
}
const personnelMode = ref<"offboarding" | "role_change">("offboarding");
const personnelHandoff = ref<{
  mode?: "offboarding" | "role_change";
  personId?: string;
  text?: string;
}>({});
watch(route, (page, prior) => {
  const handoff = silentAssistantHandoff?.page === page ? silentAssistantHandoff : undefined;
  silentAssistantHandoff = undefined;
  void revalidatePage(handoff, prior === "settings" && page === "new");
  fieldIssues.value = [];
  if (["home", "new"].includes(prior) && !["home", "new"].includes(page)) {
    formKey.value++;
    submissionResult.value = undefined;
  }
  if (page !== "personnel") personnelHandoff.value = {};
  if (page !== "procurement") procurementHandoff.value = {};
  if (
    correctionIntent.value &&
    page !==
      entryRoute[
        (correctionIntent.value.business_type === "refund"
          ? "procurement"
          : correctionIntent.value.business_type) as BusinessType
      ]
  )
    correctionIntent.value = null;
});
function applyPersonnelHandoff(value: {
  mode: "offboarding" | "role_change";
  personId?: string;
  text?: string;
}) {
  personnelMode.value = value.mode;
  personnelHandoff.value = value;
}
const canReview = computed(
  () => capabilities.value.can_review_requests === true,
);
const dutyNav = computed(() =>
  [
    ["personnel", capabilities.value.can_read_personnel],
    ["procurement", capabilities.value.can_request_procurement],
    ['finance', capabilities.value.can_read_ledger],
    ['rules', capabilities.value.can_manage_threshold],
    [
      "assets",
      (capabilities.value.readable_inventory_systems?.length ?? 0) > 0,
    ],
  ]
    .filter(([, allowed]) => allowed)
    .map(([id]) => id as string),
);
const sidebarNav = computed(() => {
  const personal = [
    { id: "requests", icon: "file", label: titles.requests },
    ...(canReview.value
      ? [{ id: "reviews", icon: "review", label: `我的待办 · ${titles.reviews}` }]
      : []),
  ];
  return interfaceView.value === "assistant"
    ? personal
    : [
        { id: "home", icon: "grid", label: titles.home },
        ...personal,
        { id: "attention", icon: "alert", label: titles.attention },
        ...dutyNav.value.map((id) => ({
          id,
          icon: id === "assets" ? "shield" : id === "personnel" ? "people" : "file",
          label: titles[id],
        })),
      ];
});
function disconnect(force = false) {
  if (busy.value && !force) return;
  revalidationGeneration++;
  sessionGeneration++;
  cancelAllCapabilitiesRequests();
  capabilitiesState.value = "idle";
  token.value = "";
  tokenInput.value = "";
  identity.value = null;
  capabilities.value = {};
  correctionIntent.value = null;
  items.value = [];
  selected.value = null;
  memorySelection.value = undefined;
  error.value = "";
  notice.value = "";
  reason.value = "";
  questions.value = [];
  backgroundState.value = "";
  listLoaded.value = false;
  lastUpdated.value = "";
  formKey.value++;
  entryMode.value = "conversation";
  submissionResult.value = undefined;
  creationAttempt = null;
  unresolvedFormCreation.value = undefined;
  capabilitiesError.value = "";
  decisionAttempt = null;
  cancellationAttempt = null;
  fieldIssues.value = [];
  personnelHandoff.value = {};
  procurementHandoff.value = {};
  resetEventAccess();
  dutyFilter.value = "";
  listOrigin.value = "requests";
  query.value = "";
  filter.value = "all";
  revalidating.value = false;
  explicitEntry = false;
  route.value = "home";
  history.replaceState(null, "", location.pathname);
  if (!force) void nextTick(() => credentialInput.value?.focus());
}
function select(item: Approval) {
  void run(async () => {
    const current = sessionGeneration;
    const origin = route.value;
    const result = await api("/" + item.id);
    if (current !== sessionGeneration || route.value !== origin) return;
    listOrigin.value = route.value === "home" ? "home" : route.value;
    selected.value = result;
    resetEventAccess();
    backgroundState.value = "";
    reason.value = "";
    decisionAttempt = null;
    route.value = "request/" + item.id;
    location.hash = routeHash(route.value);
    void focusPage();
  });
}
function openConversation() {
  entryMode.value = "conversation";
  navigate("new");
}
function openForm() {
  entryMode.value = "form";
  navigate("new");
}
function planningBody(input: PlanningInput) {
  return { ...input, memory: { ...memorySelection.value, ...input.memory } };
}
async function previewPlan(input: PlanningInput) {
  const origin = route.value;
  const form = formKey.value;
  let result: any;
  await run(async () => {
    submissionResult.value = undefined;
    result = await api("/v1/plans/preview", {
      method: "POST",
      headers: correctionIntent.value
        ? { "Correction-Id": correctionIntent.value.id }
        : {},
      body: JSON.stringify(planningBody(input)),
    });
  });
  return origin === route.value && form === formKey.value ? result : undefined;
}
function submit(input?: PlanningInput, rejectConfirmation?: (code: string) => void, retryForm = false) {
  if (!canCreate.value) {
    error.value = "当前账号没有发起业务申请的权限，请联系管理员确认。";
    return;
  }
  void run(async () => {
    questions.value = [];
    submissionResult.value = undefined;
    if (!input && !retryForm) return;
    const body = input ? JSON.stringify(planningBody(input)) : "";
    const correctionId = correctionIntent.value?.id;
    let result;
    if (rejectConfirmation || retryForm) {
      if (retryForm !== Boolean(unresolvedFormCreation.value)) return;
      const attempt = unresolvedFormCreation.value ?? { body, key: crypto.randomUUID(), correctionId };
      unresolvedFormCreation.value = attempt;
      const form = formKey.value;
      const session = sessionGeneration;
      const isCurrentForm = () => session === sessionGeneration && form === formKey.value &&
        route.value === "new" && parseAppRoute(location.hash) === "new" && entryMode.value === "form";
      try {
        result = await api("", {
          method: "POST",
          body: attempt.body,
          headers: {
            "Idempotency-Key": attempt.key,
            ...(attempt.correctionId ? { "Correction-Id": attempt.correctionId } : {}),
          },
        });
      } catch (e) {
        if (unresolvedFormCreation.value !== attempt) return;
        if (!retryForm && e instanceof ApiError) {
          const code = e.code ?? "";
          if (e.status === 409 && [
            "confirmed_plan_changed_or_expired",
            "confirmed_plan_changed",
            "procurement_lead_exception_explanation_required",
          ].includes(code)) {
            unresolvedFormCreation.value = undefined;
            if (isCurrentForm()) rejectConfirmation?.(code);
            return;
          }
          // Request validation and authorization failures reject this first POST.
          if ([400, 401, 403, 422].includes(e.status)) unresolvedFormCreation.value = undefined;
        }
        if (!isCurrentForm()) return;
        throw e;
      }
      if (unresolvedFormCreation.value !== attempt) return;
      unresolvedFormCreation.value = undefined;
      if (!isCurrentForm()) return;
    } else {
      if (creationAttempt?.body !== body)
        creationAttempt = { body, key: crypto.randomUUID() };
      result = await api("", {
        method: "POST",
        body,
        headers: {
          "Idempotency-Key": creationAttempt!.key,
          ...(correctionId ? { "Correction-Id": correctionId } : {}),
        },
      });
    }
    if (!result.id) {
      submissionResult.value = { ...result.snapshot, status: result.status };
      questions.value = result.snapshot?.questions?.length
        ? result.snapshot.questions.map((q: string) =>
            q
              .replace("或填写 employees。", "。")
              .replace("请用 facts 提供完整信息", "请补充表单中的完整信息"),
          )
        : [
            result.status === "denied"
              ? "当前身份没有申请这些资源的权限，请联系管理员核对。"
              : result.status === "blocked"
                ? "申请内容未通过检查，请检查补充说明和填写信息。"
                : "当前资源无法通过检查，请核对人员与资源信息后重试。",
          ];
      return;
    }
    creationAttempt = null;
    correctionIntent.value = null;
    formKey.value++;
    submissionResult.value = undefined;
    questions.value = [];
    selected.value = result;
    reason.value = "";
    backgroundState.value = "";
    listOrigin.value = "requests";
    route.value = "request/" + result.id;
    location.hash = routeHash(route.value);
    notice.value = "申请已提交，等待主管审批。你可以在“我的事项”查看进度。";
    await refresh({ silent: false });
  });
}
function decide(decision: "approve" | "reject") {
  void run(async () => {
    if (
      !selected.value ||
      !identity.value?.can_review ||
      selected.value.requester === identity.value.id ||
      selected.value.expired ||
      selected.value.decision ||
      selected.value.status !== "awaiting_approval"
    )
      return;
    if (decision === "reject" && !reason.value.trim())
      throw new Error("请填写未通过的原因，方便申请人修改。");
    const base = {
      decision,
      reason: reason.value.trim(),
      plan_hash: selected.value.plan_hash,
      ...(selected.value.workflow_version === 2
        ? { gate_id: selected.value.current_gate }
        : {}),
    };
    const body = JSON.stringify(base);
    if (decisionAttempt?.body !== body)
      decisionAttempt = { body, key: crypto.randomUUID() };
    selected.value = await api("/" + selected.value.id + "/decision", {
      method: "POST",
      body: JSON.stringify({ ...base, operation_id: decisionAttempt!.key }),
    });
    decisionAttempt = null;
    await refresh({ silent: false });
    notice.value =
      decision === "approve"
        ? selected.value?.workflow_version === 2
          ? "本关已批准，服务端将自动办理获准阶段。"
          : "审批已通过。申请还需要由有权限的同事开始办理。"
        : "已记录未通过原因，申请人可以查看审批意见。";
  });
}
function recover() {
  void run(async () => {
    if (selected.value) {
      selected.value = await api("/" + selected.value.id + "/recover", {
        method: "POST",
      });
      await refresh({ silent: false });
    }
  });
}
function execute() {
  void run(async () => {
    if (selected.value) {
      await api("/" + selected.value.id + "/execute", { method: "POST" });
      await refresh({ silent: false });
      notice.value = "办理进度已更新，请查看下方结果。";
    }
  });
}
function cancelRequest(reason: string) {
  void run(async () => {
    if (selected.value) {
      const body = JSON.stringify({
        request_id: selected.value.id,
        plan_hash: selected.value.plan_hash,
        reason,
      });
      if (!cancellationAttempt || cancellationAttempt.body !== body)
        cancellationAttempt = { body, key: crypto.randomUUID() };
      selected.value = await api("/" + selected.value.id + "/cancellation", {
        method: "POST",
        body: JSON.stringify({
          plan_hash: selected.value.plan_hash,
          reason,
          operation_id: cancellationAttempt.key,
        }),
      });
      await refresh({ silent: false });
      notice.value = "已停止后续办理，请核对已发生效果。";
    }
  });
}
function onManualClosed(detail: Approval) {
  if (selected.value?.id !== detail.id || !detail.manual_closure) return;
  selected.value = detail;
  items.value = items.value.map(item => item.id === detail.id
    ? { ...item, manual_closure: detail.manual_closure, business: detail.business }
    : item);
  refreshProgress();
}
function refreshProgress() {
  if (identity.value && !revalidating.value) void run(() => refresh({ silent: true }), true);
}
function onSeatRefundTodoChanged() {
  // A background refresh may already have read the list before the finance write.
  pendingSeatRefundRefresh = sessionGeneration;
  flushSeatRefundRefresh();
}
function flushSeatRefundRefresh() {
  if (pendingSeatRefundRefresh === undefined || busy.value) return;
  const current = pendingSeatRefundRefresh;
  pendingSeatRefundRefresh = undefined;
  if (current === sessionGeneration) refreshProgress();
}
onMounted(() => {
  window.addEventListener("hashchange", syncRoute);
  document.addEventListener("visibilitychange", recheckVisible);
  window.addEventListener("pageshow", recheckVisible);
  timer = setInterval(() => {
    if (!document.hidden && route.value !== "new" && route.value !== "settings")
      refreshProgress();
  }, 15000);
});
onUnmounted(() => {
  revalidationGeneration++;
  sessionGeneration++;
  cancelAllCapabilitiesRequests();
  clearInterval(timer);
  window.removeEventListener("hashchange", syncRoute);
  document.removeEventListener("visibilitychange", recheckVisible);
  window.removeEventListener("pageshow", recheckVisible);
});
function recheckVisible() {
  // Recheck identity, organization version and object authority before accepting new data.
  // A tab becoming visible does not itself change the actor or discard an authorized form.
  if (!document.hidden) refreshProgress();
}
</script>

<template>
  <div
    v-if="!identity"
    class="login-page"
    :data-capabilities-state="capabilitiesState"
    :data-capabilities-ready="capabilitiesState === 'ready' ? 'true' : 'false'"
  >
    <div class="login-story">
      <a class="app-brand" href="#home"
        ><span class="brand-mark">C<small>·</small></span
        ><span>CaseFlow<small>事务官 · 企业办事助手</small></span></a
      >
      <div class="login-story-content">
        <p class="eyebrow">把繁琐的事，交给有序的流程</p>
        <h1>从一份申请，<br />到事情办妥。</h1>
        <p>
          提交需求、主管审批、跟进结果。<br />每一步都清楚，每件事都有交代。
        </p>
        <ol class="login-journey">
          <li>
            <span>01</span>
            <div>
              <strong>描述需求</strong><small>用日常语言说清楚你要办的事</small>
            </div>
          </li>
          <li>
            <span>02</span>
            <div>
              <strong>主管确认</strong><small>看清影响，再批准办理</small>
            </div>
          </li>
          <li>
            <span>03</span>
            <div>
              <strong>查看结果</strong><small>进度和异常，都有明确记录</small>
            </div>
          </li>
        </ol>
      </div>
      <p class="login-footnote">CaseFlow / 让工作有序推进</p>
    </div>
    <main class="login-main">
      <form class="login-card" @submit.prevent="connect">
        <span class="login-icon"><UiIcon name="shield" :size="28" /></span>
        <h2>进入你的工作台</h2>
        <p class="muted">使用管理员提供的工作访问码登录。</p>
        <label for="credential"
          >工作访问码<input
            id="credential"
            ref="credentialInput"
            v-model="tokenInput"
            type="password"
            autocomplete="off"
            placeholder="粘贴你的访问码"
            required
            :disabled="busy"
        /></label>
        <p v-if="error" class="message error" role="alert">{{ error }}</p>
        <button
          type="submit"
          class="login-submit"
          :disabled="busy || !tokenInput.trim()"
        >
          {{ busy ? "正在登录…" : "进入工作台"
          }}<UiIcon name="arrow" :size="18" />
        </button>
        <p class="login-privacy">
          <UiIcon name="shield" :size="15" />
          访问码仅用于当前页面，刷新后需重新登录。
        </p>
        <details>
          <summary>还没有访问码？</summary>
          <p>
            请联系项目管理员获取与你身份对应的访问码。当前版本使用访问码登录，尚未接入企业账号或密码登录。
          </p>
        </details>
      </form>
      <p class="login-bottom">有权限的员工发起申请，由其他主管审批。</p>
    </main>
  </div>
  <div
    v-else
    class="app-shell"
    :class="'view-' + interfaceView"
    :data-capabilities-state="capabilitiesState"
    :data-capabilities-ready="capabilitiesState === 'ready' ? 'true' : 'false'"
  >
    <a
      class="skip-link"
      href="#main-content"
      @click.prevent="($refs.mainContent as HTMLElement)?.focus()"
      >跳转到主要内容</a
    >
    <aside class="app-sidebar">
      <a
        class="app-brand"
        href="#home"
        @click.prevent="
          navigate(interfaceView === 'assistant' ? 'assistant' : 'home')
        "
        ><span>CaseFlow<small>事务官</small></span></a
      >
      <div class="interface-switch" role="group" aria-label="切换界面">
        <button
          :aria-pressed="interfaceView === 'assistant'"
          :disabled="busy || revalidating"
          @click="switchInterface('assistant')"
        >
          办事助手
        </button>
        <button
          :aria-pressed="interfaceView === 'workspace'"
          :disabled="busy || revalidating"
          :title="
            attentionItems.length
              ? '需关注 ' + attentionItems.length + ' 项'
              : undefined
          "
          @click="switchInterface('workspace')"
        >
          工作台<span
            v-if="attentionItems.length"
            class="switch-count"
            aria-hidden="true"
            >{{ attentionItems.length }}</span
          >
        </button>
      </div>
      <button
        v-if="interfaceView === 'workspace'"
        class="sidebar-create"
        :disabled="busy || !canCreate"
        @click="openConversation"
      >
        <UiIcon name="plus" :size="19" /> 发起申请
      </button>
      <nav :aria-label="interfaceView === 'workspace' ? '主导航' : '事项与待办'">
        <button
          v-for="nav in sidebarNav"
          :key="nav.id"
          :class="{ active: route === nav.id }"
          :aria-current="route === nav.id ? 'page' : undefined"
          :disabled="busy"
          @click="navigate(nav.id)"
        >
          <UiIcon :name="nav.icon" />{{ nav.label
          }}<span
            v-if="nav.id === 'reviews' && reviewItems.length"
            class="nav-count"
            >{{ reviewItems.length }}</span
          ><span
            v-if="nav.id === 'attention' && attentionItems.length"
            class="nav-dot"
          />
        </button>
      </nav>
      <div
        v-show="interfaceView === 'assistant'"
        ref="assistantSide"
        class="sidebar-assistant"
      />
      <div class="sidebar-bottom">
        <nav aria-label="设置与帮助">
          <button
            :class="{ active: route === 'settings' }"
            :disabled="busy"
            @click="navigate('settings')"
          >
            <UiIcon name="settings" /> 个人设置</button
          ><button
            :class="{ active: route === 'help' }"
            :disabled="busy"
            @click="navigate('help')"
          >
            <UiIcon name="help" /> 使用帮助
          </button>
        </nav>
        <div class="account">
          <div>
            <strong>{{ identity.id }}</strong
            ><small
              >{{ roleName(identity.role) }}，{{
                identity.department_id || "部门未配置"
              }}</small
            >
          </div>
          <button
            class="account-exit"
            title="退出登录，可更换账号"
            aria-label="退出"
            :disabled="busy"
            @click="disconnect()"
          >
            退出
          </button>
        </div>
      </div>
    </aside>
    <div class="app-main">
      <header v-if="interfaceView === 'workspace'" class="app-topbar">
        <div class="breadcrumb">
          工作台<span>/</span><strong>{{ pageTitle }}</strong>
        </div>
        <div class="topbar-status">
          <span
            >{{ identity.id }} ·
            {{ identity.department_id || "部门未配置" }}</span
          >
          <span class="online-dot" /> 已登录
          <span class="topbar-date">{{ dateLabel }}</span>
        </div>
      </header>
      <main
        id="main-content"
        ref="mainContent"
        class="app-content"
        :class="{ 'assistant-content': interfaceView === 'assistant' }"
        tabindex="-1"
        :aria-busy="busy"
      >
        <p v-if="capabilitiesError" class="message error" role="alert">
          {{ capabilitiesError }}
          <button type="button" class="text-button" :disabled="busy || revalidating" @click="run(() => refresh({ retryEvents: true }))">
            重新读取权限
          </button>
        </p>
        <p v-if="deniedEvents && route === 'request/' + deniedEvents.id && deniedEvents.credential === token && deniedEvents.actor === identity.id && deniedEvents.tenant === identity.tenant" class="message caution" role="status">
          当前无法读取业务时间线。
          <button type="button" class="text-button" :disabled="busy || revalidating" @click="run(() => refresh({ retryEvents: true }))">
            重新读取业务时间线
          </button>
        </p>
        <p v-if="error" class="message error" role="alert">
          {{ error
          }}<button class="text-button" :disabled="busy" @click="run(() => refresh({ retryEvents: true }))">
            重新读取进度
          </button>
        </p>
        <p v-if="notice" class="message" role="status">{{ notice }}</p>
        <FieldErrors :issues="fieldIssues" />
        <p v-if="revalidating" class="message" role="status">
          正在重新核对当前身份与页面范围…
        </p>
        <template v-if="!revalidating">
          <AssistantConversation
            v-if="interfaceView === 'assistant' && assistantSide"
            :key="route + ':' + formKeyForAssistant"
            :api="api"
            :entry-api="route === 'assistant' ? assistantEntryApi : undefined"
            :capabilities="capabilities"
            :side-target="assistantSide"
            :conversation-id="
              route.startsWith('assistant/') ? route.slice(10) : undefined
            "
            @select="selectAssistantConversation"
            @open="selectBusiness"
            @procurement-workspace="navigate('procurement/' + $event)"
          />
          <ConversationPanel
            v-if="canCreate && route === 'new' && entryMode === 'conversation'"
            :key="'conversation-' + formKey"
            :api="api"
            :busy="busy"
            :preview="previewPlan"
            :submission-result="submissionResult"
            :memory-selection="memorySelection"
            @start="openConversation"
            @form="openForm"
            @submit="submit"
            @handoff="applyPersonnelHandoff"
            @procurement="procurementHandoff = $event"
            @reset="
              submissionResult = undefined;
              error = '';
              notice = '';
            "
          />
          <template v-if="listPage">
            <section
              v-if="route === 'home'"
              class="panel duty-home"
              aria-label="当前职责"
            >
              <h2>{{ dutyTitle }}</h2>
              <label v-if="duties.length > 1" class="duty-filter">工作视图
                <select v-model="dutyFilter" aria-label="工作视图"><option value="">推荐职责</option><option v-for="duty in duties" :key="duty" :value="duty">{{ dutyNames[duty] }}</option></select>
              </label>
              <p v-if="duties.length > 1">视图仅筛选当前身份可见事项；签署身份与独立审批规则保持。</p>
              <p>
                {{
                  capabilities.views?.duty === "finance"
                    ? "核对当前授权的采购审批、付款与退款；账务与规则入口按实际资格开放。"
                    : capabilities.views?.workspace_scope === "self"
                      ? "这里仅显示你本人的申请与允许的任务。"
                      : "按当前职责处理授权范围内的事项；具体操作仍由服务端逐项核验。"
                }}
              </p>
              <button
                v-for="page in dutyNav"
                :key="page"
                class="quiet"
                @click="navigate(page)"
              >
                {{ titles[page] }}
              </button>
            </section>
            <div class="page-heading">
              <div>
                <p class="eyebrow">
                  {{ route === "home" ? "每一件事，都在有序推进" : "办事管理" }}
                </p>
                <h1>
                  {{ route === "home" ? "我的工作进度" : pageTitle }}
                </h1>
                <p class="muted">
                  {{
                    route === "home"
                      ? "接着处理手上的工作，查看审批与办理结果。"
                      : route === "reviews"
                        ? "这里仅显示等待你审批的有效申请，自己的申请不在此列。"
                        : route === "attention"
                          ? "先核对实际结果，再决定如何处理。请勿重复发起相同申请。"
                          : route === "ready"
                            ? "这些申请已通过审批，等待有权限的同事开始办理。"
                            : "查看你发起的申请，了解当前进度与处理结果。"
                  }}
                </p>
              </div>
              <button
                v-if="route !== 'home'"
                :disabled="busy || !canCreate"
                @click="navigate('new')"
              >
                <UiIcon name="plus" :size="18" /> 发起申请
              </button>
            </div>
            <template v-if="route === 'home'">
              <div class="dashboard-metrics">
                <button
                  :disabled="busy"
                  @click="
                    navigate('requests');
                    filter = 'awaiting_approval';
                  "
                >
                  <span>我的待审批 <UiIcon name="clock" :size="18" /></span
                  ><strong>{{ listLoaded ? minePending : "—" }}</strong
                  ><small
                    >等待主管处理 <UiIcon name="arrow" :size="14"
                  /></small></button
                ><button
                  v-if="canReview"
                  :disabled="busy"
                  @click="navigate('reviews')"
                >
                  <span>待我审批 <UiIcon name="review" :size="18" /></span
                  ><strong>{{ listLoaded ? reviewItems.length : "—" }}</strong
                  ><small
                    >需要你审核的申请 <UiIcon name="arrow" :size="14"
                  /></small></button
                ><button
                  v-else
                  :disabled="busy"
                  @click="
                    navigate('requests');
                    filter = 'active';
                  "
                >
                  <span>我的办理中 <UiIcon name="refresh" :size="18" /></span
                  ><strong>{{ listLoaded ? mineActive : "—" }}</strong
                  ><small
                    >正在推进的工作 <UiIcon name="arrow" :size="14"
                  /></small></button
                ><button :disabled="busy" @click="navigate('ready')">
                  <span>待办理 <UiIcon name="file" :size="18" /></span
                  ><strong>{{ listLoaded ? readyItems.length : "—" }}</strong
                  ><small
                    >已批准，等待开始 <UiIcon name="arrow" :size="14"
                  /></small></button
                ><button
                  :disabled="busy"
                  @click="
                    navigate('requests');
                    filter = 'succeeded';
                  "
                >
                  <span>我的已完成 <UiIcon name="check" :size="18" /></span
                  ><strong>{{ listLoaded ? mineCompleted : "—" }}</strong
                  ><small
                    >查看办理结果 <UiIcon name="arrow" :size="14"
                  /></small>
                </button>
              </div>
              <div class="dashboard-feature">
                <section class="quick-service">
                  <div class="service-icon">
                    <UiIcon name="people" :size="28" />
                  </div>
                  <div>
                    <span class="eyebrow">常用办理</span>
                    <h2>选择要办的事，从入口开始</h2>
                    <p>
                      每类业务都先核对事实与计划，再由服务端按职责审批和办理。
                    </p>
                    <div
                      class="business-grid"
                      role="list"
                      aria-label="业务入口"
                    >
                      <button
                        v-for="type in businessTypes"
                        :key="type.id"
                        type="button"
                        role="listitem"
                        class="business-entry"
                        :disabled="busy || !canEnter(type.id)"
                        @click="selectBusiness(type.id)"
                      >
                        <strong>{{ type.label }}</strong>
                        <small>{{ type.hint }}</small>
                        <UiIcon name="arrow" :size="16" />
                      </button>
                    </div>
                    <button
                      class="quiet"
                      :disabled="busy || !canCreate"
                      @click="openConversation"
                    >
                      用自然语言描述需求 <UiIcon name="arrow" :size="17" />
                    </button>
                  </div>
                  <span class="feature-decoration" aria-hidden="true"
                    ><UiIcon name="people" :size="125"
                  /></span>
                </section>
                <section class="workflow-guide">
                  <h3>从申请到完成</h3>
                  <ol>
                    <li>
                      <span>1</span>
                      <div>
                        <strong>描述需求与预演</strong
                        ><small>补齐信息，核对办事计划</small>
                      </div>
                    </li>
                    <li>
                      <span>2</span>
                      <div>
                        <strong>主管审批</strong
                        ><small>核对内容与影响范围</small>
                      </div>
                    </li>
                    <li>
                      <span>3</span>
                      <div>
                        <strong>开始办理</strong
                        ><small>有权限的同事确认执行</small>
                      </div>
                    </li>
                  </ol>
                </section>
              </div>
              <button
                v-if="attentionItems.length"
                class="attention-banner"
                :disabled="busy"
                @click="navigate('attention')"
              >
                <UiIcon name="alert" /><span
                  ><strong
                    >{{ attentionItems.length }} 份可见申请需要关注</strong
                  >
                  · 查看异常原因和处理记录</span
                ><UiIcon name="arrow" :size="18" />
              </button>
            </template>
            <section class="panel request-list workspace">
              <div class="list-heading">
                <div>
                  <h2>
                    {{ route === "home" ? "最近申请" : "申请列表" }}
                    <span class="list-total">{{ filteredItems.length }}</span>
                  </h2>
                  <p>当前账号可见的最近 100 条内筛选</p>
                </div>
                <button class="quiet" :disabled="busy" @click="run(() => refresh({ silent: false }))">
                  <UiIcon name="refresh" :size="16" />
                  {{ busy ? "更新中…" : "刷新" }}
                </button>
              </div>
              <div class="list-filters">
                <label class="search-field"
                  ><UiIcon name="search" :size="18" /><input
                    v-model="query"
                    aria-label="搜索申请"
                    placeholder="搜索岗位、申请人、资源或申请编号" /></label
                ><label class="filter-field"
                  ><span>状态</span
                  ><select v-model="filter" aria-label="按状态筛选">
                    <option value="all">全部状态</option>
                    <option value="awaiting_approval">待审批</option>
                    <option value="approved_ready">待办理</option>
                    <option value="active">办理中</option>
                    <option value="succeeded">已完成</option>
                    <option value="attention">需人工处理</option>
                    <option value="closed">未通过 / 已过期</option>
                  </select></label
                >
              </div>
              <div v-if="!listLoaded" class="list-empty">
                <UiIcon name="refresh" :size="36" />
                <h3>{{ busy ? "正在读取申请…" : "暂时无法读取申请" }}</h3>
                <p>请稍后刷新重试。</p>
              </div>
              <template v-else-if="visibleItems.length"
                ><div class="request-table-head" aria-hidden="true">
                  <span>申请事项</span><span>申请人</span><span>当前状态</span
                  ><span>下一步</span><span>审批期限</span><span />
                </div>
                <ul class="request-rows">
                  <li v-for="item in visibleItems" :key="item.id">
                    <button
                      class="request-item"
                      :disabled="busy"
                      @click="select(item)"
                    >
                      <span class="request-subject"
                        ><span class="request-icon"
                          ><UiIcon name="people" :size="18" /></span
                        ><span
                          ><strong>{{ requestTitle(item) }}</strong
                          ><small>{{ item.id.slice(0, 8) }}</small></span
                        ></span
                      ><span class="request-owner">{{ item.requester }}</span
                      ><span
                        ><span class="badge" :class="statusTone(item)">{{
                          displayStatus(item)
                        }}</span></span
                      ><span class="request-next">{{
                        nextAction(item, identity)
                      }}</span
                      ><span class="request-date">{{
                        hasSeatRefundTodo(item) ? "待处理" : item.decision ? "已审批" : fmt(item.expires_at)
                      }}</span
                      ><UiIcon class="row-arrow" name="arrow" :size="16" />
                    </button>
                  </li></ul
              ></template>
              <div v-else class="list-empty">
                <span class="empty-icon"
                  ><UiIcon
                    :name="route === 'reviews' ? 'check' : 'file'"
                    :size="30"
                /></span>
                <h3>
                  {{
                    query || filter !== "all"
                      ? "没有找到匹配的申请"
                      : route === "reviews"
                        ? "暂时没有需要你审批的申请"
                        : route === "attention"
                          ? "目前没有需要关注的异常"
                          : route === "ready"
                            ? "暂时没有等待办理的申请"
                            : "还没有申请，从第一件事开始"
                  }}
                </h3>
                <p>
                  {{
                    query || filter !== "all"
                      ? "试试其他关键词，或清除筛选条件。"
                      : "新的申请和处理进度会在这里显示。"
                  }}
                </p>
                <button
                  v-if="query || filter !== 'all'"
                  class="quiet"
                  @click="
                    query = '';
                    filter = 'all';
                  "
                >
                  清除筛选</button
                ><button
                  v-else-if="['home', 'requests'].includes(route)"
                  :disabled="busy || !canCreate"
                  @click="navigate('new')"
                >
                  <UiIcon name="plus" :size="16" /> 办理员工入职
                </button>
              </div>
              <div class="list-footer">
                <span
                  >{{
                    route === "home" && !query && filter === "all"
                      ? "显示最近 " + visibleItems.length + " 条"
                      : "共 " + filteredItems.length + " 条"
                  }}<span v-if="lastUpdated">
                    · 更新于 {{ lastUpdated }}</span
                  ></span
                ><span>页面可见时自动更新</span>
              </div>
            </section>
          </template>
          <div
            v-if="route === 'new' && entryMode === 'form' && canCreate"
            class="entry-switch"
          >
            <nav class="business-tabs" aria-label="切换业务类型">
              <button
                v-for="type in businessTypes"
                :key="type.id"
                type="button"
                :class="{ active: businessType === type.id }"
                :aria-pressed="businessType === type.id"
                :disabled="busy || !canEnter(type.id)"
                @click="selectBusiness(type.id)"
              >
                {{ type.label }}
              </button>
            </nav>
            <button
              class="text-button"
              :disabled="busy"
              @click="openConversation"
            >
              ← 返回对话办事
            </button>
            <p class="muted">也可以按字段填写。对话中的未提交描述会保留。</p>
          </div>
          <RequestForm
            :memory-selection="memorySelection"
            :correction-id="correctionIntent?.id"
            :correction-source-id="correctionIntent?.source_id"
            v-if="canCreate && route === 'new' && entryMode === 'form'"
            :key="formKey"
            :busy="busy"
            :questions="questions"
            :api="api"
            :recovery-pending="Boolean(unresolvedFormCreation)"
            @submit="submit"
            @retry="submit(undefined, undefined, true)"
            @cancel="navigate('home')"
          />
          <section
            v-if="route === 'new' && !canCreate"
            class="panel list-empty"
          >
            <UiIcon name="shield" :size="36" />
            <h2>当前账号暂不能发起入职申请</h2>
            <p>
              当前身份的入职办理或目录范围未获授权。请联系管理员核对组织关系，当前页面不会读取入职目录或提交业务操作。
            </p>
            <button class="quiet" @click="navigate('home')">返回工作台</button>
          </section>
          <RequestDetail
            v-if="
              route.startsWith('request/') &&
              selected &&
              route === 'request/' + selected.id
            "
            :key="selected.id"
            v-model:reason="reason"
            v-model:background-state="backgroundState"
            :selected="selected"
            :identity="identity"
            :busy="busy"
            :api="api"
            :event-access-denied="eventAccessDenied"
            @decide="decide"
            @execute="execute"
            @cancel="cancelRequest"
            @recover="recover"
            @refresh="refreshProgress"
            @seat-refund-todo-changed="onSeatRefundTodoChanged"
            @manual-closed="onManualClosed"
            @back="navigate(listOrigin)"
            @new="openConversation"
            @correction="resumeCorrection"
          />
          <div
            v-else-if="route.startsWith('request/')"
            class="panel list-empty"
          >
            <h2>{{ busy ? "正在读取申请…" : "无法打开申请详情" }}</h2>
            <button
              class="quiet"
              :disabled="busy"
              @click="navigate('requests')"
            >
              返回我的事项
            </button>
          </div>
          <AssetInventoryPanel
            v-if="route === 'assets' && moduleAllowed"
            :key="'assets-' + formKey"
            :api="api"
            :identity="identity"
          />
          <PersonnelPanel
            v-if="
              (route === 'personnel' || route.startsWith('personnel/')) &&
              moduleAllowed
            "
            :key="'personnel-' + formKey"
            :initial-request-id="
              route.startsWith('personnel/') ? route.slice(10) : undefined
            "
            :api="api"
            :identity="identity"
            :initial-mode="personnelMode"
            :initial-person-id="personnelHandoff.personId"
            :initial-text="personnelHandoff.text"
            @open-request="navigate('personnel/' + $event)"
            :capabilities="capabilities"
            :correction="correctionIntent"
          />
          <ProcurementPanel
            v-if="(['procurement', 'finance', 'rules'].includes(route) || procurementConversationId) && moduleAllowed"
            :key="'procurement-' + route + formKey"
            :api="api"
            :identity="identity"
            :correction="correctionIntent"
            :initial-purpose="procurementHandoff.purpose"
            :conversation-id="procurementConversationId"
            :mode="route === 'finance' ? 'ledger' : route === 'rules' ? 'rules' : 'procurement'"
            @return-to-conversation="navigate('assistant/' + $event)"
          />
          <section v-if="!moduleAllowed" class="panel list-empty" role="status">
            <h2>当前入口不在你的授权范围内</h2>
            <p>
              该模块需要相应业务职责，或当前无法确认能力。未请求该模块的数据。
            </p>
            <button @click="navigate('home')">返回工作台</button>
          </section>
          <section v-if="route === 'settings'" class="settings-page">
            <div class="page-heading">
              <div>
                <p class="eyebrow">让下次填写更轻松</p>
                <h1>个人设置</h1>
                <p class="muted">
                  管理常用资料、个人偏好和会话记录。保存前请核对内容。
                </p>
              </div>
            </div>
            <MemoryPanel
              :key="token"
              :token="token"
              :role="identity.role"
              @selection="memorySelection = $event"
              @session-invalid="disconnect(true)"
            />
            <details v-if="identity.role === 'admin'" class="panel admin-tools">
              <summary>管理员工具</summary>
              <p><a href="/traces">打开技术追踪与回放</a></p>
              <p><a href="/eval">打开评测看板</a></p>
            </details>
          </section>
          <section v-if="route === 'help'" class="help-page">
            <div class="page-heading">
              <div>
                <p class="eyebrow">使用帮助</p>
                <h1>知道下一步，就能继续办事。</h1>
              </div>
            </div>
            <div class="panel help-content">
              <h2>我是申请人</h2>
              <p>
                在首页“对话办事”描述需求，点击“生成办事计划”。根据问题补充资料，核对右侧计划、影响和制度依据，再点击“确认计划并提交审批”。也可以使用表单按字段填写。提交后到“我的事项”查看审批进度。
              </p>
              <h2>我是审批主管</h2>
              <p>
                打开“我的待办”，核对人员、权限和影响范围；展开操作记录可以查看预演、回滚限制和制度依据。申请人不能审批自己的申请。未通过时需要填写原因。
              </p>
              <h2>审批通过了，为什么还没办完？</h2>
              <p>
                阶段审批只授权当前计划中的相应范围。支持自动办理的申请由后台在条件满足后继续，可能仍须其他独立关口审批或等待生效时间；请以申请详情、收据和后台状态为准。历史非自动申请可能需要有权人员开始办理。
              </p>
              <h2>出现异常时怎么办？</h2>
              <p>
                打开“需关注”或申请详情，查看哪些操作成功、撤销或结果未知。有权限的处理人可核对实际结果并结案。请不要通过新建相同申请来重试。
              </p>
              <h2>为什么名单显示为脱敏内容？</h2>
              <p>
                服务端会保护员工信息，申请详情可能展示脱敏标记。这是已提交申请的保护措施，并不表示名单丢失。未提交表单只在当前页面暂存，刷新或退出会清空。
              </p>
              <h2>找不到较早的申请？</h2>
              <p>
                当前工作台只加载账号可见的最近 100
                条申请，统计和搜索也限于这些记录。已有申请链接可以直接打开；更早记录请联系管理员查询。
              </p>
            </div>
          </section>
        </template>
      </main>
      <footer v-if="interfaceView === 'workspace'" class="app-footer">
        CaseFlow 事务官<span
          >申请与办理进度保存在服务端 · 当前时间以北京时间显示</span
        >
      </footer>
    </div>
  </div>
</template>
