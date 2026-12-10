<script setup lang="ts">
import { reactive } from "vue";
import UiIcon from "./UiIcon.vue";
import { token } from "./session";

// 每条证据都能点开制度原文：服务端按 chunk_id 回原文与字符区间，
// 前端只负责把命中区间高亮出来，不自己猜"哪一段是引用的"。
type Evidence = {
  chunk_id: string;
  citation: string;
  quote: string;
  source?: string;
  char_start?: number;
  char_end?: number;
  superseded_by?: string[];
};

const props = defineProps<{ evidence: Evidence[]; compact?: boolean }>();

const open = reactive<Record<string, boolean>>({});
const loading = reactive<Record<string, boolean>>({});
const errors = reactive<Record<string, string>>({});
const loaded = reactive<Record<string, any>>({});

async function load(item: Evidence, force = false) {
  if (loaded[item.chunk_id] && !force) return;
  loading[item.chunk_id] = true;
  errors[item.chunk_id] = "";
  try {
    const response = await fetch("/v1/policies/chunk", {
      method: "POST",
      headers: {
        Authorization: "Bearer " + token.value,
        "Content-Type": "application/json",
      },
      body: JSON.stringify({ chunk_id: item.chunk_id, quote: item.quote }),
    });
    const body = await response.json();
    if (!response.ok) {
      throw new Error(
        response.status === 403
          ? "当前身份没有查看制度原文的权限。"
          : response.status === 409
            ? "原文与检索时的引用不一致，已拒绝展示。请联系管理员重建索引。"
            : response.status === 404
              ? "这条制度原文已不在当前语料中。"
              : "制度原文暂时不可用，请稍后重试。",
      );
    }
    loaded[item.chunk_id] = body;
  } catch (e) {
    errors[item.chunk_id] = e instanceof Error ? e.message : "读取失败";
  } finally {
    loading[item.chunk_id] = false;
  }
}

async function toggle(item: Evidence) {
  open[item.chunk_id] = !open[item.chunk_id];
  if (open[item.chunk_id]) await load(item);
}

// 把整篇正文切成 前文 / 命中 / 后文，命中段用 <mark> 高亮。
function parts(item: Evidence) {
  const doc = loaded[item.chunk_id];
  if (!doc) return null;
  const body: string = doc.body ?? "";
  const start = Number(doc.char_start ?? 0);
  const end = Number(doc.char_end ?? 0);
  if (!(start >= 0 && end > start && end <= body.length)) return null;
  return {
    before: body.slice(0, start),
    hit: body.slice(start, end),
    after: body.slice(end),
  };
}
</script>

<template>
  <div class="evidence-list">
    <blockquote v-for="item in evidence" :key="item.chunk_id" class="evidence">
      <strong>{{ item.citation }}</strong>
      <p>{{ item.quote }}</p>
      <p v-if="item.superseded_by?.length" class="evidence-version">
        <UiIcon name="alert" :size="14" />
        该主题存在旧版本（{{
          item.superseded_by.join("、")
        }}），本计划按现行版本执行。
      </p>
      <button type="button" class="text-button evidence-toggle" @click="toggle(item)">
        {{ open[item.chunk_id] ? "收起原文" : "查看原文段落" }}
        <UiIcon name="arrow" :size="14" />
      </button>
      <p v-if="loading[item.chunk_id]" class="muted">正在读取原文…</p>
      <p v-if="errors[item.chunk_id]" class="message error" role="alert">
        {{ errors[item.chunk_id] }}
      </p>
      <template v-if="open[item.chunk_id] && parts(item)">
        <div class="evidence-source">
          <p class="muted">
            {{ loaded[item.chunk_id].title }} ·
            {{ loaded[item.chunk_id].version }} · 生效
            {{ loaded[item.chunk_id].effective_date }}
            <span v-if="loaded[item.chunk_id].superseded_date">
              · 已于 {{ loaded[item.chunk_id].superseded_date }} 被取代</span
            >
          </p>
          <template v-if="compact">
            <pre class="evidence-hit">{{ parts(item)!.hit }}</pre>
          </template>
          <template v-else>
            <pre
              class="evidence-body"
            ><span>{{ parts(item)!.before }}</span><mark>{{ parts(item)!.hit }}</mark><span>{{ parts(item)!.after }}</span></pre>
          </template>
          <p class="muted evidence-range">
            字符区间 {{ loaded[item.chunk_id].char_start }}–{{
              loaded[item.chunk_id].char_end
            }}
            · 来源文件 {{ loaded[item.chunk_id].source }}
          </p>
        </div>
      </template>
    </blockquote>
  </div>
</template>

<style scoped>
.evidence {
  margin: 10px 0;
  padding: 10px 14px;
  border-left: 3px solid #d5dae4;
  background: #f6f8fb;
}
.evidence p {
  margin: 6px 0;
}
.evidence-version {
  color: #8a5b12;
  font-size: 13px;
}
.evidence-toggle {
  padding: 4px 0;
}
.evidence-source {
  margin-top: 8px;
  border-top: 1px dashed #dce4e8;
  padding-top: 8px;
}
.evidence-body,
.evidence-hit {
  max-height: 320px;
  overflow: auto;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  background: #fff;
  border: 1px solid #e1e7ea;
  border-radius: 6px;
  padding: 12px;
  font-size: 13px;
  line-height: 1.7;
}
.evidence-body mark,
.evidence-hit {
  background: #fff1c2;
  color: inherit;
}
.evidence-range {
  font-size: 12px;
}
</style>
