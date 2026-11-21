<script setup lang="ts">
import Card from './Card.vue';
defineProps<{ title: string }>();
</script>
<template><Card :title="title" class="action-panel"><slot /><template v-if="$slots.footer" #footer><slot name="footer" /></template></Card></template>
