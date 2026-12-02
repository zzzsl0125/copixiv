<script setup lang="ts">
defineProps<{
  title: string
}>()
</script>

<template>
  <section class="bg-white rounded-lg shadow border border-gray-200 px-5 py-4">
    <div
      class="flex flex-wrap items-center justify-between gap-2 pb-3 mb-3 border-b border-gray-100"
    >
      <div class="flex items-center gap-2">
        <slot name="icon" />
        <h3 class="text-sm font-semibold text-gray-900">{{ title }}</h3>
        <slot name="title-extra" />
      </div>
      <div v-if="$slots.actions" class="flex flex-wrap items-center gap-3">
        <slot name="actions" />
      </div>
    </div>
    <slot />
  </section>
</template>
