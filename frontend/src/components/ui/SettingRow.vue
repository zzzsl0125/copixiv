<script setup lang="ts">
import { computed } from 'vue'
import { Check, RefreshCw } from '@lucide/vue'
import HelpTooltip from './HelpTooltip.vue'

const props = withDefaults(
  defineProps<{
    label: string
    forId?: string
    help?: string
    helpLabel?: string
    layout?: 'row' | 'switch' | 'top'
    saving?: boolean
    saved?: boolean
    savedTestId?: string
  }>(),
  {
    layout: 'row',
    saving: false,
    saved: false,
  },
)

const rootClass = computed(() => {
  if (props.layout === 'switch') {
    return 'flex items-center justify-between gap-4 py-2 first:pt-0 last:pb-0'
  }
  if (props.layout === 'top') {
    return 'flex flex-col sm:flex-row sm:items-start sm:justify-between gap-2 sm:gap-6 py-2 first:pt-0 last:pb-0'
  }
  return 'flex flex-col sm:flex-row sm:items-center sm:justify-between gap-2 sm:gap-6 py-2 first:pt-0 last:pb-0'
})

const labelWrapClass = computed(() => {
  if (props.layout === 'switch') {
    return 'flex items-center gap-1.5 min-w-0'
  }
  if (props.layout === 'top') {
    return 'flex items-center gap-1.5 sm:w-56 shrink-0 sm:pt-1.5'
  }
  return 'flex items-center gap-1.5 sm:w-56 shrink-0'
})

const controlWrapClass = computed(() => {
  if (props.layout === 'switch') {
    return 'flex items-center gap-2 shrink-0'
  }
  if (props.layout === 'top') {
    return 'flex-1 flex items-start gap-2 min-w-0'
  }
  return 'flex-1 flex items-center gap-2 min-w-0'
})
</script>

<template>
  <div :class="rootClass">
    <div :class="labelWrapClass">
      <label v-if="forId" :for="forId" class="text-sm font-medium text-gray-700">
        {{ label }}
      </label>
      <span v-else class="text-sm font-medium text-gray-700">{{ label }}</span>
      <HelpTooltip v-if="$slots.help" :label="helpLabel || `${label}说明`">
        <slot name="help" />
      </HelpTooltip>
      <HelpTooltip
        v-else-if="help"
        :label="helpLabel || `${label}说明`"
        :text="help"
      />
    </div>
    <div :class="controlWrapClass">
      <slot />
      <span
        class="w-4 shrink-0 flex items-center justify-center"
        :class="layout === 'top' ? 'pt-1.5' : ''"
      >
        <RefreshCw v-if="saving" class="w-3.5 h-3.5 animate-spin text-blue-500" />
        <Check
          v-else-if="saved"
          :data-testid="savedTestId"
          class="w-3.5 h-3.5 text-emerald-600"
        />
      </span>
    </div>
  </div>
</template>
