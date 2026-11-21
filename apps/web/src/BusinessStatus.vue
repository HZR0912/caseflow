<script setup lang="ts">
import { labels } from './workflow';
defineProps<{ status?: string }>();
</script>
<template><span class="badge business-status" role="status">{{ labels[status || ''] || status || '状态待核实' }}</span></template>
