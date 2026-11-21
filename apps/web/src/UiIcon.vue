<script setup lang="ts">
withDefaults(defineProps<{ name: string; size?: number }>(), { size: 20 });
const paths: Record<string, string> = {
  grid: "M3 3h7v7H3z M14 3h7v7h-7z M3 14h7v7H3z M14 14h7v7h-7z",
  file: "M14 2H5v20h14V7z M14 2v6h5 M8 12h8 M8 16h6",
  check: "M5 12l4 4L19 6",
  review: "M9 3H5v18h14V3h-4 M9 2h6v4H9z M8 13l3 3 5-6",
  plus: "M12 5v14 M5 12h14",
  arrow: "M5 12h14 M14 7l5 5-5 5",
  back: "M19 12H5 M10 7l-5 5 5 5",
  search: "M21 21l-6-6 M17 10a7 7 0 1 1-14 0 7 7 0 0 1 14 0",
  clock: "M12 8v5l3 2 M22 12a10 10 0 1 1-20 0 10 10 0 0 1 20 0",
  user: "M16 7a4 4 0 1 1-8 0 4 4 0 0 1 8 0 M4 22v-3a8 8 0 0 1 16 0v3",
  people:
    "M15 7a4 4 0 1 1-8 0 4 4 0 0 1 8 0 M3 21v-3a8 8 0 0 1 16 0v3 M18 4a4 4 0 0 1 0 7 M21 14a7 7 0 0 1 2 5",
  alert: "M12 3L2 21h20z M12 9v5 M12 17v1",
  settings: "M4 7h16 M4 17h16 M8 4v6 M16 14v6",
  refresh: "M20 7a9 9 0 1 0 1 10 M20 2v6h-6",
  logout: "M9 3H3v18h6 M9 12h13 M17 7l5 5-5 5",
  shield: "M12 2l9 4v6c0 5-5 8-9 10-4-2-9-5-9-10V6z M8 12l3 3 5-6",
  mail: "M3 5h18v14H3z M3 5l9 8 9-8",
  code: "M8 5l-6 7 6 7 M16 5l6 7-6 7 M14 3l-4 18",
  help: "M22 12a10 10 0 1 1-20 0 10 10 0 0 1 20 0 M9 8a3 3 0 0 1 6 1c0 2-3 2-3 5 M12 17v1",
};
</script>
<template>
  <svg
    :width="size"
    :height="size"
    viewBox="0 0 24 24"
    fill="none"
    stroke="currentColor"
    stroke-width="1.7"
    stroke-linecap="round"
    stroke-linejoin="round"
    aria-hidden="true"
  >
    <path :d="paths[name] ?? paths.file" />
  </svg>
</template>
