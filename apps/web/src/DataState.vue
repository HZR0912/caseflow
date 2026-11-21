<script setup lang="ts">
defineProps<{ state: string; message?: string }>();
const labels: Record<string, string> = {
  loading: '正在读取…', empty: '当前范围内暂无记录', forbidden: '当前身份无权读取',
  network_error: '网络读取失败，请重试', history_missing: '历史记录缺失，无法核实',
  not_applicable: '本业务不适用', zero: '已核实为零', unknown: '尚未核验',
};
</script>
<template><p :data-state="state" :role="['forbidden', 'network_error'].includes(state) ? 'alert' : 'status'">{{ message || labels[state] || '状态待核实' }}</p></template>
