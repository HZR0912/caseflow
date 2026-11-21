<script setup lang="ts">
defineProps<{ title?: string }>();
</script>
<template>
  <section class="panel ui-card">
    <header v-if="title || $slots.header"><slot name="header"><h2>{{ title }}</h2></slot></header>
    <div class="ui-card-body"><slot /></div>
    <footer v-if="$slots.footer"><slot name="footer" /></footer>
  </section>
</template>
