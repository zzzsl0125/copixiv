<script setup lang="ts">
import { ChevronRight } from '@lucide/vue'

defineProps<{
  title: string
  modelValue: boolean
  hasActiveChild?: boolean
  toggleTestId?: string
  first?: boolean
}>()

const emit = defineEmits<{
  'update:modelValue': [value: boolean]
}>()
</script>

<template>
  <div>
    <button
      type="button"
      :data-testid="toggleTestId"
      :aria-expanded="modelValue"
      class="w-full flex items-center justify-between pb-1 text-xs font-semibold text-gray-500 hover:text-gray-800 uppercase tracking-wider cursor-pointer transition-colors"
      :class="first ? 'pt-0.5' : 'pt-3'"
      @click="emit('update:modelValue', !modelValue)"
    >
      <span class="inline-flex items-center gap-1.5">
        <span>{{ title }}</span>
        <span
          v-if="!modelValue && hasActiveChild"
          class="w-1.5 h-1.5 rounded-full bg-blue-500"
        />
      </span>
      <ChevronRight
        class="w-4 h-4 text-gray-400 transition-transform duration-200"
        :class="modelValue ? 'rotate-90' : ''"
      />
    </button>
    <div v-if="modelValue" class="mt-1 space-y-1">
      <slot />
    </div>
  </div>
</template>
