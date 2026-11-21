<script setup lang="ts">
import { computed } from "vue";
import EvidenceExcerpt from "./EvidenceExcerpt.vue";
import PlanDag from "./PlanDag.vue";
import { operationName, risks, memorySources } from "./workflow";
const permissionNames: Record<string, string> = {
  read: "只读",
  write: "读写",
  admin: "管理",
};
const props = defineProps<{ result: any }>();
const facts = computed(() => props.result.facts ?? {});
const steps = computed<any[]>(() => props.result.plan?.steps ?? []);
const stepName = (id: string) =>
  operationName(steps.value.find((s) => s.id === id)?.operation ?? id);
const previewStep = (id: string) =>
  props.result.preview?.steps?.find((s: any) => s.step_id === id);
const fields: Record<string, string> = {
  role: "岗位 / 团队",
  start_date: "入职日期",
  end_date: "权限截止",
  email_domain: "邮箱域",
  repo_id: "代码仓库",
  project_id: "工单项目",
  permission: "仓库权限",
};
</script>

<template>
  <div class="plan-preview">
    <h3 v-if="result.facts">已识别的信息</h3>
    <dl v-if="result.facts" class="review-values">
      <div>
        <dt>办理人数</dt>
        <dd>
          {{ facts.employees?.length || 0 }} 人已提供名单<span
            v-if="facts.quantity"
          >
            / 共 {{ facts.quantity }} 人</span
          >
        </dd>
      </div>
      <div v-for="(label, field) in fields" :key="field">
        <dt>{{ label }}</dt>
        <dd>
          {{
            field === "permission"
              ? permissionNames[facts[field]] || "待补充"
              : facts[field] || "待补充"
          }}
          <small
            v-if="
              result.memory_context?.sources?.find(
                (s: any) => s.field === field && s.source !== 'explicit',
              )
            "
            class="fact-source"
          >
            来自{{
              memorySources[
                result.memory_context.sources.find(
                  (s: any) => s.field === field,
                ).source
              ]
            }}
          </small>
        </dd>
      </div>
      <div v-if="facts.paid_item">
        <dt>软件席位 / 预计总价</dt>
        <dd>
          {{ facts.paid_item }} / ¥{{
            (
              ((facts.unit_price_cents || 0) * (facts.employees?.length || 0)) /
              100
            ).toFixed(2)
          }}
        </dd>
      </div>
      <div v-if="facts.assignment_ticket_ids?.length">
        <dt>需分配的工单</dt>
        <dd>{{ facts.assignment_ticket_ids.join("、") }}</dd>
      </div>
    </dl>
    <details v-if="facts.employees?.length">
      <summary>核对名单（展示信息已脱敏）</summary>
      <ul>
        <li v-for="(employee, index) in facts.employees" :key="index">
          {{ employee.name }} · {{ employee.username }}
        </li>
      </ul>
      <p class="muted">
        原始姓名和账号以左侧需求为准；脱敏结果不会用作提交参数。
      </p>
    </details>
    <template v-if="steps.length">
      <h3>准备执行 {{ steps.length }} 项操作</h3>
      <PlanDag :steps="steps" :preview="result.preview" />
      <ol class="planned-steps">
        <li v-for="(step, index) in steps" :key="step.id">
          <span class="planned-number">{{ index + 1 }}</span>
          <div>
            <strong>{{ operationName(step.operation) }}</strong>
            <span class="step-risk"
              >{{ risks[step.risk] || step.risk }}风险</span
            >
            <p v-if="step.depends_on?.length" class="muted">
              前置：{{ step.depends_on.map(stepName).join("、") }}
            </p>
            <p
              v-if="previewStep(step.id)"
              :class="[
                'dry-run-result',
                { conflict: previewStep(step.id).status === 'conflict' },
              ]"
            >
              {{
                previewStep(step.id).status === "ok"
                  ? "预演通过"
                  : previewStep(step.id).status === "pending_financial_review"
                    ? "待财务核验"
                    : previewStep(step.id).status === "pending_resource_review"
                      ? "待资源核验"
                      : previewStep(step.id).status === "conflict"
                        ? "预演冲突：" + previewStep(step.id).code
                        : "预演未完成"
              }}
            </p>
            <details>
              <summary>操作范围与失败处理</summary>
              <p>{{ step.rollback }}</p>
              <pre>{{ JSON.stringify(step.arguments, null, 2) }}</pre>
            </details>
          </div>
        </li>
      </ol>
      <ul class="warnings">
        <li v-for="warning in result.plan.warnings" :key="warning">
          {{ warning }}
        </li>
      </ul>
      <p
        v-for="assumption in result.plan.assumptions"
        :key="assumption"
        class="muted"
      >
        {{ assumption }}
      </p>
    </template>
    <details
      v-if="result.evidence?.length"
      :open="result.status === 'evidence_only'"
    >
      <summary>
        制度依据 · {{ result.evidence.length }} 条（可展开原文）
      </summary>
      <EvidenceExcerpt :evidence="result.evidence" />
    </details>
  </div>
</template>
