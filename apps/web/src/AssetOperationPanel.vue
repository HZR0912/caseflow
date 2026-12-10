<script lang="ts">
type Attempt = Readonly<{ scope: string; key: string; body: string }>;
// Keep uncertain submissions through panel remounts without persisting confirmations to storage.
const pendingSubmissions = new Map<string, Attempt>();
</script>

<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, shallowRef, watch } from "vue";
import { ApiError } from "./session";
const props = defineProps<{
  snapshot: any;
  api: (path: string, init?: RequestInit) => Promise<any>;
  identity: { id: string; tenant: string };
}>();
const emit = defineEmits<{ subjectInactive: [message: string] }>();
const repo = ref("");
const member = ref("");
const source = ref("");
const receiver = ref("");
const prepared = ref<{ fingerprint: string; result: any } | null>(null);
const request = ref<any>(null);
const effects = ref<any[]>([]);
const error = ref("");
const readError = ref("");
const busy = ref(false);
const inactive = ref(false);
let generation = 0;
let readLease: symbol | undefined;
let previewSequence = 0;
let timer: ReturnType<typeof setInterval>;
const scope = () => JSON.stringify([props.identity.tenant, props.identity.id]);
const storageKey = () =>
  `caseflow-asset-request:${props.identity.tenant}:${props.identity.id}`;
const trackedId = ref<string | null>(sessionStorage.getItem(storageKey()));
const pending = shallowRef(pendingSubmissions.get(scope()));

function inputs() {
  const snapshot = props.snapshot;
  if (!snapshot?.complete || inactive.value) return null;
  const items = snapshot.systems.code.items;
  const account = items.find((r: any) => r.resource_type === "account" && !r.protected && r.facts.external_id === source.value);
  const repository = items.find((r: any) => r.resource_type === "repository" && r.id === repo.value);
  const membership = items.find((r: any) => r.resource_type === "membership" && r.id === member.value);
  if (!account || !repository || !membership) return null;
  const actions = [["code.transfer_owner", repository], ["code.revoke_member", membership]].map(([operation, item]) => ({
    operation,
    arguments: {
      snapshot_id: snapshot.id,
      person_id: snapshot.person_id,
      resource_id: item.id,
      expected_version: item.version,
      source_account_id: source.value,
      ...(operation === "code.transfer_owner" ? { receiver_account_id: receiver.value } : {}),
    },
  }));
  return { actions, fingerprint: JSON.stringify([actions, account.id, account.version]) };
}
const currentInputs = computed(inputs);
watch(() => currentInputs.value?.fingerprint, () => {
  previewSequence++;
  prepared.value = null;
}, { flush: "sync" });
watch(() => props.snapshot, (value, previous) => {
  if (value && !previous) inactive.value = false;
});

function sessionRevoked(e: any) {
  if (!(e?.message === "subject_inactive" || (e instanceof ApiError && (e.status === 401 || e.code === "subject_inactive")))) return false;
  generation++;
  readLease = undefined;
  inactive.value = true;
  busy.value = false;
  request.value = null;
  effects.value = [];
  prepared.value = null;
  trackedId.value = null;
  sessionStorage.removeItem(storageKey());
  repo.value = member.value = source.value = receiver.value = "";
  readError.value = "";
  error.value = e.message;
  emit("subjectInactive", e.message);
  return true;
}
async function refresh() {
  const id = trackedId.value;
  if (!id || readLease || inactive.value) return;
  const current = generation;
  const lease = (readLease = Symbol());
  const isCurrent = () => current === generation && trackedId.value === id && readLease === lease;
  try {
    try {
      const row = await props.api(`/v1/approval-requests/${id}`);
      if (!isCurrent()) return;
      request.value = row;
    } catch (e: any) {
      if (!isCurrent() || sessionRevoked(e)) return;
      request.value = null;
      effects.value = [];
      if (e instanceof ApiError && (e.status === 403 || e.status === 404)) {
        trackedId.value = null;
        sessionStorage.removeItem(storageKey());
      }
      readError.value = e.message;
      return;
    }
    try {
      const facts = await props.api(`/v1/assets/operations/${id}/effects`);
      if (!isCurrent()) return;
      effects.value = facts.items;
      readError.value = "";
    } catch (e: any) {
      if (!isCurrent() || sessionRevoked(e)) return;
      effects.value = [];
      readError.value = e.message;
    }
  } finally {
    if (readLease === lease) readLease = undefined;
  }
}
async function preview() {
  if (busy.value || inactive.value || pending.value) return;
  const current = generation;
  const sequence = ++previewSequence;
  const input = currentInputs.value;
  busy.value = true;
  prepared.value = null;
  error.value = "";
  try {
    if (!input) throw new Error("请从当前快照选择仓库、成员与原账号");
    const result = await props.api("/v1/assets/operations/preview", {
      method: "POST",
      body: JSON.stringify({ actions: input.actions }),
    });
    if (current === generation && sequence === previewSequence)
      prepared.value = { fingerprint: input.fingerprint, result };
  } catch (e: any) {
    if (current === generation && !sessionRevoked(e) && sequence === previewSequence) error.value = e.message;
  } finally {
    if (current === generation) busy.value = false;
  }
}
function clearAttempt(attempt: Attempt) {
  if (pendingSubmissions.get(attempt.scope) === attempt) pendingSubmissions.delete(attempt.scope);
  pending.value = undefined;
}
async function submit(recovery = false) {
  if (busy.value || inactive.value) return;
  let attempt = pending.value;
  if (recovery !== Boolean(attempt)) return;
  if (!attempt) {
    const input = currentInputs.value;
    const confirmation = prepared.value;
    if (!input || !confirmation || input.fingerprint !== confirmation.fingerprint) return;
    attempt = {
      scope: scope(),
      key: crypto.randomUUID(),
      body: JSON.stringify({
        actions: input.actions,
        auto_execute: true,
        confirmed_plan_digest: confirmation.result.confirmation_digest,
        auto_confirmation: confirmation.result.auto_confirmation,
      }),
    };
    pendingSubmissions.set(attempt.scope, attempt);
    pending.value = attempt;
  }
  const current = generation;
  busy.value = true;
  error.value = "";
  prepared.value = null;
  try {
    const result = await props.api("/v1/assets/operations", {
      method: "POST",
      headers: { "Idempotency-Key": attempt.key },
      body: attempt.body,
    });
    if (current !== generation) return;
    if (!result?.id) throw new Error("未收到申请编号，请恢复本次提交。");
    clearAttempt(attempt);
    readLease = undefined;
    trackedId.value = result.id;
    request.value = null;
    effects.value = [];
    readError.value = "";
    sessionStorage.setItem(storageKey(), result.id);
    await refresh();
  } catch (e: any) {
    if (current !== generation || sessionRevoked(e)) return;
    if (!recovery && e instanceof ApiError && e.status === 409 &&
      (e.code === "confirmed_plan_changed_or_expired" || e.code === "confirmed_plan_changed")) {
      clearAttempt(attempt);
      error.value = "计划确认已变化或过期，请重新核对后再提交。";
    } else {
      error.value = e.message;
    }
  } finally {
    if (current === generation) busy.value = false;
  }
}
watch(scope, () => {
  generation++;
  readLease = undefined;
  request.value = null;
  effects.value = [];
  prepared.value = null;
  busy.value = false;
  inactive.value = false;
  error.value = readError.value = "";
  repo.value = member.value = source.value = receiver.value = "";
  pending.value = pendingSubmissions.get(scope());
  trackedId.value = sessionStorage.getItem(storageKey());
  void refresh();
});
onMounted(() => {
  void refresh();
  timer = setInterval(() => {
    if (!busy.value) void refresh();
  }, 3000);
});
onUnmounted(() => {
  generation++;
  clearInterval(timer);
});
</script>
<template>
  <section class="panel" aria-label="阶段资产操作">
    <h3>仓库职责交接与成员撤权</h3>
    <p>
      第一关主管确认职责交接，完成 Owner
      过户后，第二位安全审批人确认撤权。已完成效果会保留；身份和其他资产不会自动回收。
    </p>
    <p v-if="inactive || !snapshot?.complete">四系统盘点尚未完整，当前无法提交资产操作。</p>
    <template v-else>
      <div class="asset-fields">
        <label
          >仓库<select v-model="repo" aria-label="仓库">
            <option value="">请选择</option>
            <option
              v-for="r in snapshot.systems.code.items.filter(
                (r: any) => r.resource_type === 'repository',
              )"
              :key="r.id"
              :value="r.id"
            >
              {{ r.id }}
            </option>
          </select></label
        >
        <label
          >待撤销成员<select v-model="member" aria-label="待撤销成员">
            <option value="">请选择</option>
            <option
              v-for="r in snapshot.systems.code.items.filter(
                (r: any) => r.resource_type === 'membership',
              )"
              :key="r.id"
              :value="r.id"
            >
              {{ r.id }}
            </option>
          </select></label
        >
        <label
          >原账号<select v-model="source" aria-label="原账号">
            <option value="">请选择</option>
            <option
              v-for="r in snapshot.systems.code.items.filter(
                (r: any) => r.resource_type === 'account' && !r.protected,
              )"
              :key="r.id"
              :value="r.facts.external_id"
            >
              {{ r.facts.external_id }}
            </option>
          </select></label
        >
        <label
          >接收账号 ID<input v-model="receiver" aria-label="接收账号 ID"
        /></label>
      </div>
      <button :disabled="busy || !!pending" @click="preview">核对限定计划</button>
      <p v-if="prepared">
        范围与版本已核对。资源条件和当前资格将在每次办理时再次核验，尚未批准。
      </p>
      <button v-if="prepared" :disabled="busy" @click="submit()">
        确认并提交双关口自动办理
      </button>
    </template>
    <template v-if="pending && !inactive">
      <p v-if="!busy">上次资产申请提交的结果尚未确认。</p>
      <button :disabled="busy" @click="submit(true)">恢复上次资产申请提交</button>
    </template>
    <p v-if="error" role="alert">{{ error }}</p>
    <p v-if="readError" role="alert">{{ readError }}</p>
    <template v-if="request">
      <p>
        申请 {{ request.id }} · {{ request.status }} · 当前关口
        {{ request.current_gate || "已结束" }}
      </p>
      <p>
        下一责任人：{{
          request.status === "succeeded"
            ? "办理已完成"
            : request.candidate_ids?.join("、") ||
              request.waiting_reason ||
              "等待核验"
        }}
      </p>
      <p v-if="request.waiting_reason && request.status !== 'succeeded'">
        等待/阻塞原因：{{ request.waiting_reason }}
      </p>
      <p v-for="step in request.execution?.steps || []" :key="step.step_id">
        步骤 {{ step.step_id }} · {{ step.status
        }}<span v-if="step.code"> · {{ step.code }}</span>
      </p>
      <article v-for="effect in effects" :key="effect.receipt_key">
        <p>
          {{ effect.resource_id }} · {{ effect.operation }} · 收据
          {{ effect.receipt_key }}
        </p>
        <p>实际后版本 {{ effect.after_version }}</p>
        <details>
          <summary>已提交的前后变化</summary>
          <pre>{{ JSON.stringify(effect.changes, null, 2) }}</pre>
        </details>
      </article>
    </template>
  </section>
</template>

<style scoped>
.asset-fields {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
  gap: 12px;
  margin: 16px 0;
}
.asset-fields label {
  display: flex;
  flex-direction: column;
  gap: 6px;
  min-width: 0;
}
.asset-fields select,
.asset-fields input {
  width: 100%;
  min-width: 0;
  box-sizing: border-box;
}
section,
article,
details {
  min-width: 0;
  overflow-wrap: anywhere;
}
pre {
  max-width: 100%;
  overflow: auto;
}
</style>
