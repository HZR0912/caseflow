<script setup lang="ts">
defineProps<{ id: string; label: string; error?: string }>();
</script>
<template><div class="ui-field"><label :for="id">{{ label }}</label><slot :describedby="error ? id + '-error' : undefined" /><p v-if="error" :id="id + '-error'" role="alert" class="error">{{ error }}</p></div></template>
