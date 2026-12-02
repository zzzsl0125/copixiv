<script setup lang="ts">
import { HelpCircle } from '@lucide/vue'

defineProps<{
  text?: string
  label?: string
}>()
</script>

<template>
  <span class="relative inline-flex items-center group align-middle">
    <button
      type="button"
      :aria-label="label || '说明'"
      class="inline-flex items-center justify-center rounded-full text-gray-400 hover:text-gray-600 focus:outline-none focus-visible:ring-2 focus-visible:ring-blue-500 cursor-help"
    >
      <HelpCircle class="w-3.5 h-3.5" />
    </button>
    <span
      role="tooltip"
      class="pointer-events-none absolute bottom-full left-1/2 -translate-x-1/2 sm:left-0 sm:translate-x-0 mb-2 w-64 sm:w-72 rounded-md bg-gray-900 px-3 py-2 text-xs leading-relaxed text-gray-100 shadow-lg whitespace-normal text-left font-normal opacity-0 invisible group-hover:opacity-100 group-hover:visible group-focus-within:opacity-100 group-focus-within:visible transition-opacity duration-150 z-40"
    >
      <slot>{{ text }}</slot>
    </span>
  </span>
</template>
