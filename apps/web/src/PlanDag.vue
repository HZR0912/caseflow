<script setup lang="ts">
import { computed } from "vue";
import { operationName, risks } from "./workflow";

// 用结构化 plan.steps 画层，而不是渲染后端生成的 Mermaid 文本：
// 前端没有 mermaid 运行时（离线部署不能依赖 CDN），而且 plan 本身就带
// depends_on / saga_group / risk，信息比一段图语法更全。
type Step = {
  id: string;
  operation: string;
  depends_on?: string[];
  saga_group?: string;
  risk?: string;
  reversibility?: string;
};

const props = defineProps<{ steps: Step[]; preview?: any }>();

const previewStatus = (id: string) =>
  props.preview?.steps?.find((s: any) => s.step_id === id)?.status;

// 按实际依赖分层，不依赖数组顺序；缺失或循环依赖不能画成独立步骤。
const graph = computed(() => {
  const depth: Record<string, number> = {};
  const pending = new Map(props.steps.map((step) => [step.id, step]));
  if (pending.size !== props.steps.length) return { levels: [], invalid: true };
  while (pending.size) {
    const ready = [...pending.values()].filter((step) =>
      (step.depends_on ?? []).every((id) => Object.hasOwn(depth, id)),
    );
    if (!ready.length) return { levels: [], invalid: true };
    for (const step of ready) {
      const deps = step.depends_on ?? [];
      depth[step.id] = deps.length
        ? Math.max(...deps.map((id) => depth[id])) + 1
        : 0;
      pending.delete(step.id);
    }
  }
  const rows: Step[][] = [];
  for (const step of props.steps) {
    (rows[depth[step.id]] ??= []).push(step);
  }
  return {
    levels: rows.map((row, index) => ({ index, steps: row })),
    invalid: false,
  };
});
const levels = computed(() => graph.value.levels);

// 按 saga_group 复用颜色：同一补偿分组的步骤在图上视觉相连。
const groups = computed(() => {
  const seen: string[] = [];
  for (const step of props.steps)
    if (step.saga_group && !seen.includes(step.saga_group))
      seen.push(step.saga_group);
  return seen;
});
const groupTone = (group?: string) =>
  group ? `g${groups.value.indexOf(group) % 6}` : "g0";
</script>

<template>
  <div
    class="plan-dag"
    role="group"
    :aria-label="`计划依赖图，共 ${steps.length} 步`"
  >
    <p v-if="graph.invalid" role="alert">
      计划依赖缺失或存在循环，无法确认办理顺序；请重新读取服务器计划。
    </p>
    <p class="muted dag-summary">
      {{ steps.length }} 步 · {{ levels.length }} 层 ·
      {{ groups.length }} 个补偿分组。
      箭头指向依赖：后一步必须等前面的步骤完成。
    </p>
    <ol class="dag-levels">
      <li v-for="level in levels" :key="level.index">
        <span class="dag-level-label">第 {{ level.index + 1 }} 层</span>
        <div class="dag-row">
          <div
            v-for="step in level.steps"
            :key="step.id"
            :class="['dag-node', groupTone(step.saga_group)]"
          >
            <strong>{{ operationName(step.operation) }}</strong>
            <span class="dag-meta">
              <span :class="['risk', step.risk]"
                >{{ risks[step.risk ?? ""] }}风险</span
              >
              <span v-if="step.reversibility" class="dag-rev">{{
                {
                  reversible: "可逆",
                  compensable: "可补偿",
                  irreversible: "不可逆",
                }[step.reversibility] ?? step.reversibility
              }}</span>
            </span>
            <small v-if="step.depends_on?.length" class="dag-deps">
              ←
              {{
                step.depends_on
                  .map((d) => {
                    const index = steps.findIndex((s) => s.id === d);
                    return index < 0
                      ? "未找到依赖步骤"
                      : `步骤 ${index + 1} · ${operationName(steps[index].operation)}`;
                  })
                  .join("、")
              }}
            </small>
            <small
              v-if="previewStatus(step.id)"
              :class="['dag-preview', previewStatus(step.id)]"
            >
              预演：{{
                previewStatus(step.id) === "ok"
                  ? "通过"
                  : previewStatus(step.id) === "pending_financial_review"
                    ? "待财务核验"
                    : previewStatus(step.id) === "pending_resource_review"
                      ? "待资源核验"
                      : previewStatus(step.id) === "conflict"
                        ? "冲突"
                        : "跳过"
              }}
            </small>
          </div>
        </div>
      </li>
    </ol>
    <p class="dag-legend muted">
      <span
        v-for="(group, index) in groups"
        :key="group"
        :data-group="group"
        class="dag-legend-item"
      >
        <i :class="['dag-dot', groupTone(group)]" />补偿组 {{ index + 1 }}
      </span>
    </p>
    <details class="dag-equivalent" :open="steps.length > 12">
      <summary>完整步骤与真实依赖列表（{{ steps.length }} 步）</summary>
      <ol>
        <li v-for="step in steps" :key="step.id">
          {{ operationName(step.operation) }}（{{ step.id }}）；
          前置：{{ step.depends_on?.join('、') || '无' }}。
        </li>
      </ol>
    </details>
  </div>
</template>

<style scoped>
.plan-dag {
  margin: 12px 0 18px;
  overflow-x: auto;
}
.dag-summary {
  margin: 0 0 10px;
  font-size: 13px;
}
.dag-levels {
  list-style: none;
  padding: 0;
  margin: 0;
}
.dag-levels > li {
  display: flex;
  gap: 12px;
  align-items: flex-start;
  padding: 6px 0 6px 0;
  position: relative;
  border-left: 2px dashed #d5dae4;
  padding-left: 14px;
  margin-left: 4px;
}
.dag-levels > li:last-child {
  border-left-color: transparent;
}
.dag-level-label {
  min-width: 56px;
  font-size: 12px;
  color: #657785;
}
.dag-row {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
.dag-node {
  min-width: 150px;
  border: 1px solid #dce4e8;
  border-left-width: 4px;
  border-radius: 8px;
  padding: 8px 10px;
  background: #fff;
  display: flex;
  flex-direction: column;
  gap: 3px;
  font-size: 13px;
  max-width: 100%;
  box-sizing: border-box;
  overflow-wrap: anywhere;
}
.dag-equivalent { font-size: 15px; line-height: 1.6; overflow-wrap: anywhere; }
@media (max-width: 600px) {
  .dag-levels > li { flex-direction: column; }
  .dag-node { min-width: 0; }
}
.dag-node small {
  color: #657785;
  font-size: 11px;
}
.dag-meta {
  display: flex;
  gap: 6px;
  align-items: center;
}
.dag-rev {
  font-size: 11px;
  color: #657785;
}
.dag-preview.ok {
  color: #1c54cd;
}
.dag-preview.conflict {
  color: #ad4335;
}
/* 六个分组色，按出现顺序分配 */
.dag-node.g0 {
  border-left-color: #1e59da;
}
.dag-node.g1 {
  border-left-color: #2f6fb2;
}
.dag-node.g2 {
  border-left-color: #8a5b12;
}
.dag-node.g3 {
  border-left-color: #8b3f7a;
}
.dag-node.g4 {
  border-left-color: #4a6b2a;
}
.dag-node.g5 {
  border-left-color: #5c5c8a;
}
.dag-legend {
  display: flex;
  flex-wrap: wrap;
  gap: 14px;
  font-size: 11px;
  margin-top: 8px;
}
.dag-legend-item {
  display: inline-flex;
  align-items: center;
  gap: 5px;
}
.dag-dot {
  width: 9px;
  height: 9px;
  border-radius: 50%;
  display: inline-block;
  background: #1e59da;
}
.dag-dot.g1 {
  background: #2f6fb2;
}
.dag-dot.g2 {
  background: #8a5b12;
}
.dag-dot.g3 {
  background: #8b3f7a;
}
.dag-dot.g4 {
  background: #4a6b2a;
}
.dag-dot.g5 {
  background: #5c5c8a;
}
</style>
