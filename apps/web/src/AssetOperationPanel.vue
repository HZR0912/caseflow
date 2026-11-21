<script setup lang="ts">
import { onMounted, onUnmounted, ref, watch } from "vue";
const props = defineProps<{
  snapshot: any;
  api: (path: string, init?: RequestInit) => Promise<any>;
  identity: { id: string; tenant: string };
}>();
const repo = ref("");
const member = ref("");
const source = ref("");
const receiver = ref("");
const prepared = ref<any>(null);
const request = ref<any>(null);
const effects = ref<any[]>([]);
const error = ref("");
const busy = ref(false);
let generation = 0;
let timer: ReturnType<typeof setInterval>;
const key = () =>
  `caseflow-asset-request:${props.identity.tenant}:${props.identity.id}`;
function actions() {
  const items = props.snapshot.systems.code.items;
  return [
    ["code.transfer_owner", repo.value],
    ["code.revoke_member", member.value],
  ].map(([operation, id]) => {
    const item = items.find((r: any) => r.id === id);
    if (!item) throw new Error("请从当前快照选择仓库与成员");
    return {
      operation,
      arguments: {
        snapshot_id: props.snapshot.id,
        person_id: props.snapshot.person_id,
        resource_id: id,
        expected_version: item.version,
        source_account_id: source.value,
        ...(operation === "code.transfer_owner"
          ? { receiver_account_id: receiver.value }
          : {}),
      },
    };
  });
}
function clearPrepared() {
  prepared.value = null;
}
watch(
  () => [
    props.snapshot?.id,
    repo.value,
    member.value,
    source.value,
    receiver.value,
  ],
  clearPrepared,
);
async function refresh() {
  const id = request.value?.id || sessionStorage.getItem(key());
  if (!id) return;
  const current = generation;
  try {
    const row = await props.api(`/v1/approval-requests/${id}`);
    const facts = await props.api(`/v1/assets/operations/${id}/effects`);
    if (current !== generation) return;
    request.value = row;
    effects.value = facts.items;
  } catch (e: any) {
    if (current !== generation) return;
    request.value = null;
    effects.value = [];
    prepared.value = null;
    sessionStorage.removeItem(key());
    error.value = e.message;
  }
}
async function preview() {
  const current = generation;
  busy.value = true;
  error.value = "";
  try {
    const result = await props.api("/v1/assets/operations/preview", {
      method: "POST",
      body: JSON.stringify({ actions: actions() }),
    });
    if (current === generation) prepared.value = result;
  } catch (e: any) {
    if (current === generation) {
      prepared.value = null;
      error.value = e.message;
    }
  } finally {
    if (current === generation) busy.value = false;
  }
}
async function submit() {
  const current = generation;
  busy.value = true;
  error.value = "";
  try {
    const result = await props.api("/v1/assets/operations", {
      method: "POST",
      headers: { "Idempotency-Key": crypto.randomUUID() },
      body: JSON.stringify({
        actions: actions(),
        auto_execute: true,
        confirmed_plan_digest: prepared.value.confirmation_digest,
        auto_confirmation: prepared.value.auto_confirmation,
      }),
    });
    if (current !== generation) return;
    request.value = result;
    sessionStorage.setItem(key(), request.value.id);
    prepared.value = null;
    await refresh();
  } catch (e: any) {
    if (current === generation) error.value = e.message;
  } finally {
    if (current === generation) busy.value = false;
  }
}
watch(
  () => [props.identity.id, props.identity.tenant],
  () => {
    generation++;
    request.value = null;
    effects.value = [];
    prepared.value = null;
    busy.value = false;
    repo.value = member.value = source.value = receiver.value = "";
    void refresh();
  },
);
onMounted(() => {
  void refresh();
  timer = setInterval(refresh, 3000);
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
    <p v-if="!snapshot?.complete">四系统盘点尚未完整，当前无法提交资产操作。</p>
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
      <button :disabled="busy" @click="preview">核对限定计划</button>
      <p v-if="prepared">
        范围与版本已核对。资源条件和当前资格将在每次办理时再次核验，尚未批准。
      </p>
      <button v-if="prepared" :disabled="busy" @click="submit">
        确认并提交双关口自动办理
      </button>
    </template>
    <p v-if="error" role="alert">{{ error }}</p>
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
