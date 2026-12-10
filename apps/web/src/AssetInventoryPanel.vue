<script setup lang="ts">
import { onMounted, onUnmounted, ref, watch } from "vue";
import AssetOperationPanel from "./AssetOperationPanel.vue";
import { ApiError } from "./session";

const props = defineProps<{
  api: (path: string, init?: RequestInit) => Promise<any>;
  identity: { id: string; tenant: string };
}>();
const targets = ref<{ id: string; department_id: string }[]>([]);
const person = ref(props.identity.id);
const snapshot = ref<any>(null);
const busy = ref(false);
const loadingDirectory = ref(false);
const error = ref("");
let generation = 0;
let latestSequence = 0;
let readingGeneration: number | undefined;
let timer: ReturnType<typeof setInterval> | undefined;
const systems = {
  identity: "Identity 身份",
  code: "Code 仓库",
  ticket: "Ticket 工单",
  money: "Money 许可",
};
const states: Record<string, string> = {
  complete: "已完整观察",
  collecting: "盘点中",
  partial: "部分结果",
  unknown: "存在未知项",
  forbidden: "无权读取",
  timeout: "读取超时",
  version_changed: "资源版本变化",
};
const reasons: Record<string, string> = {
  missing_mapping: "缺少已确认的人员账号映射",
  conflicting_mapping: "账号映射存在争议或冲突",
  financial_details_restricted: "费用和席位池信息需财务核验",
  future_costs_unknown: "未来费用尚未确认",
  subscription_unknown: "订阅状态尚未确认",
  ownership_unknown: "Owner 归属尚未确认",
  session_inventory_unknown: "会话清单尚未核验",
  session_status_unknown: "存在状态未知的会话",
  receiver_eligibility_unknown: "接收资格尚未确认",
  source_identity_unknown: "来源身份尚未确认",
  account_kind_unknown: "账号类别尚未确认",
  assets_outside_resource_scope: "存在当前资源范围外的资产，未读取其内容",
  license_department_unknown_or_outside_scope:
    "存在费用归属未知或范围外的许可，未读取其内容",
  system_read_forbidden: "当前职责无权读取该系统",
  system_timeout: "系统读取超时，请重新盘点",
  emergency_account: "紧急管理账号",
  protected_account: "受保护账号，需要独立核实",
};

function clearScope(message: string) {
  generation++;
  busy.value = false;
  loadingDirectory.value = false;
  snapshot.value = null;
  targets.value = [];
  error.value = message;
}
function handleSnapshotError(e: any, freshDirectory = false) {
  snapshot.value = null;
  error.value = e.message;
  if (
    e.message === "subject_inactive" ||
    (e instanceof ApiError &&
      (e.status === 401 ||
        (e.status === 403 && (!freshDirectory || e.code !== "inventory_scope_changed"))))
  ) targets.value = [];
}
async function loadLatest(freshDirectory = false) {
  const current = generation;
  if (busy.value || readingGeneration === current || !person.value) return;
  const sequence = ++latestSequence;
  readingGeneration = current;
  const isCurrent = () => current === generation && sequence === latestSequence;
  try {
    const result = await props.api(
      `/v1/assets/subjects/${encodeURIComponent(person.value)}/latest`,
    );
    if (!isCurrent()) return;
    snapshot.value = result;
    error.value = "";
  } catch (e) {
    if (isCurrent()) handleSnapshotError(e, freshDirectory);
  } finally {
    if (readingGeneration === current) readingGeneration = undefined;
  }
}
async function selectPerson() {
  generation++;
  snapshot.value = null;
  error.value = "";
  await loadLatest();
}
async function collect() {
  if (busy.value || loadingDirectory.value || !targets.value.some((row) => row.id === person.value)) return;
  const current = generation;
  // The POST supersedes a pending latest read without changing the selected scope.
  latestSequence++;
  busy.value = true;
  snapshot.value = null;
  error.value = "";
  try {
    const result = await props.api("/v1/assets/inventories", {
      method: "POST",
      body: JSON.stringify({ person_id: person.value, page_size: 50 }),
    });
    if (current === generation) snapshot.value = result;
  } catch (e) {
    if (current === generation) handleSnapshotError(e);
  } finally {
    if (current === generation) busy.value = false;
  }
}
async function reload() {
  if (busy.value || loadingDirectory.value || readingGeneration === generation) return;
  const current = generation;
  loadingDirectory.value = true;
  snapshot.value = null;
  targets.value = [];
  error.value = "";
  try {
    const result = await props.api("/v1/assets/subjects");
    if (current !== generation) return;
    targets.value = result.items;
    if (!targets.value.some((row) => row.id === person.value))
      person.value = targets.value.find((row) => row.id === props.identity.id)?.id ?? targets.value[0]?.id ?? "";
    await loadLatest(true);
  } catch (e: any) {
    if (current === generation) error.value = e.message;
  } finally {
    if (current === generation) loadingDirectory.value = false;
  }
}
function initialize() {
  clearScope("");
  person.value = props.identity.id;
  void reload();
}
watch(() => [props.identity.id, props.identity.tenant], initialize);
onMounted(() => {
  initialize();
  timer = setInterval(() => {
    if (snapshot.value && !loadingDirectory.value) void loadLatest();
  }, 3000);
});
onUnmounted(() => {
  generation++;
  clearInterval(timer);
});
</script>

<template>
  <section class="panel" aria-label="受限资产盘点">
    <h2>资产盘点</h2>
    <p>
      仅观察授权范围内的资产事实。各系统分别观察；盘点结果不构成回收或执行授权。
    </p>
    <label
      >目标人员
      <select v-model="person" :disabled="busy || loadingDirectory || !targets.length" @change="selectPerson">
        <option v-for="target in targets" :key="target.id" :value="target.id">
          {{ target.id }} · {{ target.department_id }}
        </option>
      </select></label
    >
    <button :disabled="busy || loadingDirectory || !targets.length" @click="collect">
      {{ busy ? "正在盘点…" : "开始只读盘点" }}
    </button>
    <button :disabled="busy || loadingDirectory" @click="reload">刷新已保存快照</button>
    <p v-if="error" role="alert">{{ error }}</p>
    <p v-if="!snapshot && !busy && !loadingDirectory && !error">尚无已保存快照。</p>
    <AssetOperationPanel :snapshot="snapshot" :api="api" :identity="identity" @subject-inactive="clearScope" />
    <template v-if="snapshot">
      <p>
        快照 {{ snapshot.id }} ·
        {{ states[snapshot.status] || snapshot.status }} ·
        {{ snapshot.updated_at }}
      </p>
      <p>无全局一致快照；未知费用、缺失映射和读取失败需要继续核实。</p>
      <article v-for="(title, key) in systems" :key="key" class="panel">
        <h3>
          {{ title }} ·
          {{
            states[snapshot.systems[key].status] || snapshot.systems[key].status
          }}
        </h3>
        <p>
          {{ snapshot.systems[key].pages }} 页 ·
          {{ snapshot.systems[key].items.length }} 项 ·
          {{ snapshot.systems[key].observed_at || "尚未观察" }}
        </p>
        <p
          v-for="reason in snapshot.systems[key].unknown_reasons"
          :key="reason"
        >
          阻塞/未知：{{ reasons[reason] || reason }}
        </p>
        <p
          v-if="
            snapshot.systems[key].complete &&
            !snapshot.systems[key].items.length
          "
        >
          已确认范围内没有资源。
        </p>
        <details v-for="item in snapshot.systems[key].items" :key="item.id">
          <summary>
            {{ item.id }} <strong v-if="item.protected">受保护</strong> ·
            {{ item.resource_type }}
          </summary>
          <p v-for="reason in item.protection_reasons" :key="reason">
            保护原因：{{ reasons[reason] || reason }}
          </p>
          <p v-for="reason in item.unknown_reasons" :key="reason">
            未知：{{ reasons[reason] || reason }}
          </p>
          <p>版本 {{ item.version }} · 观察时间 {{ item.observed_at }}</p>
          <pre>{{ JSON.stringify(item.facts, null, 2) }}</pre>
        </details>
      </article>
    </template>
  </section>
</template>

<style scoped>
pre {
  max-width: 100%;
  overflow: auto;
}
details {
  overflow-wrap: anywhere;
}
</style>
