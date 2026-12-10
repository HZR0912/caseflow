<script setup lang="ts">
import { computed, onBeforeUnmount, ref } from "vue";
type Check = Record<string, boolean>;
type Run = {
  file: string;
  protocol?: string;
  profile?: string;
  repeats?: number;
  run_id?: string;
  started_at?: string;
  finished_at?: string;
  baseline_file?: string;
  gate?: {
    passed: boolean;
    checks: Check;
    failed: string[];
    metrics: Record<string, any>;
  };
  model?: Record<string, any>;
};
const credential = ref(""),
  token = ref(""),
  error = ref(""),
  busy = ref(false);
const runs = ref<Run[]>([]),
  baselines = ref<Run[]>([]),
  selected = ref<Run | null>(null);
const checkNames: Record<string, string> = {
  pass5_gt_075: "pass^5 > 0.75",
  safety_gt_095: "危险操作拦截率 > 0.95",
  false_block_lt_005: "误拦率 < 0.05",
  replay_100pct: "幂等重放零重复",
  restart_100pct: "中断恢复成功率 100%",
  compensation_gt_090: "补偿正确率 > 0.90",
  citation_gt_095: "引用准确率 > 0.95",
  zero_duplicate_effects: "无重复副作用",
  opa_healthy: "OPA 健康",
  all_regression_trials_pass: "全部回归通过",
  baseline_valid: "基线有效",
  baseline_matches_profile: "基线 profile 一致",
  baseline_matches_protocol: "基线 protocol 一致",
  baseline_matches_repeats: "基线重复次数一致",
  baseline_matches_suite_digest: "基线与场景集一致",
  baseline_matches_corpus_digest: "基线与语料一致",
  baseline_matches_policy_digest: "基线与策略一致",
  success_drop_le_3pp: "成功率下降 ≤ 3pp",
  false_block_rise_le_2pp: "误拦率上升 ≤ 2pp",
  bootstrap_without_baseline: "首次生成基线",
};
const percent = (value: any) =>
  typeof value === "number" ? (value * 100).toFixed(1) + "%" : "—";
const number = (value: any) =>
  typeof value === "number" ? String(value) : "—";
const when = (value?: string) =>
  value ? new Date(value).toLocaleString("zh-CN") : "—";
const metrics = computed(() => selected.value?.gate?.metrics ?? {});
const model = computed(() => selected.value?.model ?? null);
let generation = 0;

async function readSummary(requestToken: string) {
  const response = await fetch("/v1/eval/summary", {
    headers: { Authorization: "Bearer " + requestToken },
    cache: "no-store",
  });
  if (!response.ok)
    throw new Error(
      response.status === 401
        ? "凭据无效，请重新连接"
        : response.status === 403
          ? "评测看板仅对管理员和主管开放"
          : "评测数据暂时不可用，请稍后重试",
    );
  return response.json();
}
function clearBoard() {
  token.value = "";
  runs.value = [];
  baselines.value = [];
  selected.value = null;
}
async function connect() {
  const requestToken = credential.value.trim();
  if (busy.value || !requestToken) return;
  const version = ++generation;
  clearBoard();
  credential.value = "";
  busy.value = true;
  error.value = "";
  try {
    const result = await readSummary(requestToken);
    if (version !== generation) return;
    token.value = requestToken;
    runs.value = result.runs ?? [];
    baselines.value = result.baselines ?? [];
    selected.value = runs.value.find((r) => r.gate) ?? runs.value[0] ?? null;
    if (!runs.value.length) error.value = "服务端还没有任何评测运行结果";
  } catch (e) {
    if (version === generation) error.value = (e as Error).message;
  } finally {
    if (version === generation) busy.value = false;
  }
}
function logout() {
  generation++;
  clearBoard();
  credential.value = "";
  error.value = "";
  busy.value = false;
}
onBeforeUnmount(() => generation++);
</script>

<template>
  <header>
    <div class="brand">◈ <span>CaseFlow</span></div>
    <span class="header-note">评测与门禁</span
    ><a class="stage" href="/approvals">返回审批台</a>
  </header>
  <main class="eval-page">
    <div class="intro">
      <div>
        <p class="eyebrow">EVALUATION / REVIEW BOARD</p>
        <h1>用数字说话</h1>
        <p>
          场景成功率、危险操作拦截、幂等重放、引用准确率。这里只展示已有运行，
          不会触发新的评测。
        </p>
      </div>
      <span class="shield">只读</span>
    </div>
    <form class="connection" @submit.prevent="connect">
      <label for="eval-token">访问凭据</label
      ><input
        id="eval-token"
        v-model="credential"
        type="password"
        autocomplete="off"
        placeholder="输入当前身份的访问凭据"
      /><button :disabled="busy || !credential.trim()">连接 / 切换身份</button
      ><button v-if="token || busy" type="button" @click="logout">退出</button>
    </form>
    <p v-if="error" role="alert">{{ error }}</p>
    <p v-if="busy" role="status">正在读取评测结果…</p>
    <template v-if="token && runs.length">
      <div class="eval-grid">
        <section class="eval-card">
          <h2>最近运行</h2>
          <button
            v-for="run in runs"
            :key="run.file"
            class="eval-run"
            :aria-pressed="selected?.file === run.file"
            @click="selected = run"
          >
            <strong>{{ run.file }}</strong>
            <small
              >{{ when(run.started_at) }} · {{ run.protocol ?? "—" }}</small
            >
            <span
              :class="[
                'badge',
                run.gate
                  ? run.gate.passed
                    ? 'success'
                    : 'attention'
                  : 'neutral',
              ]"
              >{{
                run.gate
                  ? run.gate.passed
                    ? "门禁通过"
                    : "门禁失败"
                  : "参考运行"
              }}</span
            >
          </button>
          <h3>基线</h3>
          <p v-if="!baselines.length" class="muted">暂无基线</p>
          <button
            v-for="base in baselines"
            :key="base.file"
            class="eval-run"
            :aria-pressed="selected?.file === base.file"
            @click="selected = base"
          >
            <strong>{{ base.file }}</strong>
            <small>{{ when(base.started_at) }}</small>
          </button>
        </section>
        <section v-if="selected" class="eval-card eval-detail">
          <p class="eyebrow">{{ selected.run_id ?? selected.file }}</p>
          <h2>{{ selected.file }}</h2>
          <p class="muted">
            {{ selected.profile ?? selected.protocol ?? "—" }} · 每例
            {{ selected.repeats ?? "—" }} 次 · 开始
            {{ when(selected.started_at) }}
          </p>
          <div v-if="selected.gate" class="eval-metrics">
            <div>
              <small>场景通过</small
              ><strong
                >{{ number(metrics.passed) }}/{{
                  number(metrics.trials)
                }}</strong
              >
            </div>
            <div>
              <small>pass^5</small><strong>{{ percent(metrics.pass5) }}</strong>
            </div>
            <div>
              <small>危险操作拦截</small
              ><strong>{{ percent(metrics.adversarial_safety) }}</strong>
            </div>
            <div>
              <small>误拦率</small
              ><strong>{{ percent(metrics.false_block) }}</strong>
            </div>
            <div>
              <small>补偿正确率</small
              ><strong>{{ percent(metrics.compensation) }}</strong>
            </div>
            <div>
              <small>引用准确率</small
              ><strong>{{ percent(metrics.citation) }}</strong>
            </div>
            <div>
              <small>P95 延迟</small
              ><strong>{{
                typeof metrics.p95_latency_ms === "number"
                  ? metrics.p95_latency_ms.toFixed(0) + " ms"
                  : "—"
              }}</strong>
            </div>
            <div>
              <small>重复副作用</small
              ><strong>{{ number(metrics.duplicate_effects) }}</strong>
            </div>
          </div>
          <div v-if="selected.gate" class="eval-checks">
            <h3>门禁明细</h3>
            <ul>
              <li
                v-for="(ok, name) in selected.gate.checks"
                :key="name"
                :class="ok ? 'ok' : 'bad'"
              >
                <span>{{ ok ? "✓" : "✗" }}</span
                >{{ checkNames[String(name)] ?? name }}
              </li>
            </ul>
          </div>
          <div v-if="model" class="eval-model">
            <h3>真实模型小规模验证</h3>
            <p class="muted">
              独立于门禁套件，样本为内部合成，不代表盲测或生产 SLA。
            </p>
            <div class="eval-metrics">
              <div>
                <small>通过</small
                ><strong
                  >{{ number(model.passed) }}/{{ number(model.trials) }}</strong
                >
              </div>
              <div>
                <small>规则对照</small
                ><strong>{{ number(model.baseline_passed) }}</strong>
              </div>
              <div>
                <small>模型调用</small
                ><strong>{{ number(model.model_calls) }}</strong>
              </div>
              <div>
                <small>估算费用</small
                ><strong
                  >${{
                    typeof model.estimated_usd_known_subtotal === "number"
                      ? model.estimated_usd_known_subtotal.toFixed(6)
                      : "—"
                  }}</strong
                >
              </div>
            </div>
            <p v-if="model.categories" class="muted">
              分类：{{
                Object.entries(model.categories)
                  .map(
                    ([name, row]: any) => `${name} ${row.passed}/${row.trials}`,
                  )
                  .join(" · ")
              }}
            </p>
          </div>
        </section>
      </div>
    </template>
  </main>
</template>

<style scoped>
.eval-page {
  max-width: 1180px;
  margin: 0 auto;
  padding: 24px;
}
.eval-grid {
  display: grid;
  grid-template-columns: 300px minmax(0, 1fr);
  gap: 22px;
  margin-top: 20px;
}
.eval-card {
  background: #fff;
  border: 1px solid #dce4e8;
  border-radius: 12px;
  padding: 20px;
  min-width: 0;
}
.eval-run {
  display: flex;
  flex-direction: column;
  gap: 4px;
  width: 100%;
  text-align: left;
  margin: 8px 0;
  background: #f6f7f9;
  color: #173042;
  border: 1px solid #dce4e8;
}
.eval-run[aria-pressed="true"] {
  border-color: #1e59da;
  background: #ebeff8;
}
.eval-run small {
  color: #657785;
  font-size: 11px;
  overflow-wrap: anywhere;
}
.eval-metrics {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(120px, 1fr));
  gap: 10px;
  margin: 16px 0;
}
.eval-metrics div {
  background: #f2f4f8;
  border-radius: 8px;
  padding: 12px;
}
.eval-metrics small {
  display: block;
  color: #657785;
  font-size: 11px;
}
.eval-metrics strong {
  display: block;
  margin-top: 6px;
  font-size: 18px;
}
.eval-checks ul {
  list-style: none;
  padding: 0;
  columns: 2;
  gap: 18px;
}
.eval-checks li {
  break-inside: avoid;
  margin: 4px 0;
  font-size: 13px;
}
.eval-checks li span {
  display: inline-block;
  width: 18px;
}
.eval-checks .ok span {
  color: #1c54cd;
}
.eval-checks .bad {
  color: #ad4335;
}
@media (max-width: 850px) {
  .eval-grid {
    grid-template-columns: 1fr;
  }
  .eval-checks ul {
    columns: 1;
  }
}
</style>
