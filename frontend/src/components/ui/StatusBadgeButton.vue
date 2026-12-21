<template>
  <button
    type="button"
    @click="$emit('click', $event)"
    :class="computedClasses"
    class="px-3 py-1 inline-flex items-center text-xs leading-5 font-semibold rounded-full border transition-colors hover:shadow-sm cursor-pointer disabled:opacity-50 disabled:cursor-not-allowed"
  >
    <slot />
  </button>
</template>

<script setup lang="ts">
import { computed } from 'vue'

const props = withDefaults(defineProps<{
  active: boolean
  activeTheme?: 'yellow' | 'purple' | 'green' | 'red' | 'gray'
  inactiveTheme?: 'gray' | 'red' | 'yellow' | 'purple' | 'green'
}>(), {
  activeTheme: 'green',
  inactiveTheme: 'gray',
})

defineEmits<{ (e: 'click', event: MouseEvent): void }>()

const themeMap: Record<string, string> = {
  yellow: 'bg-yellow-100 text-yellow-800 border-yellow-200',
  purple: 'bg-purple-100 text-purple-800 border-purple-200',
  green: 'bg-green-100 text-green-800 border-green-200',
  red: 'bg-red-100 text-red-800 border-red-200',
  gray: 'bg-gray-100 text-gray-800 border-gray-200',
}

const computedClasses = computed(() => {
  const theme = props.active ? props.activeTheme : props.inactiveTheme
  return themeMap[theme] || themeMap.gray
})
</script>
