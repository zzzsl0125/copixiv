<script setup lang="ts">
import { computed } from 'vue'
import { useSources } from '../../composables/useSources'

const props = withDefaults(
  defineProps<{
    source: string
    variant?: 'card' | 'list'
    useDisplayName?: boolean
    suffix?: string
    showIcon?: boolean
    testId?: string
  }>(),
  {
    variant: 'list',
    useDisplayName: false,
    suffix: '',
    showIcon: undefined,
  },
)

const { getSourceMeta } = useSources()

const meta = computed(() => getSourceMeta(props.source))

const effectiveShowIcon = computed(
  () => props.showIcon ?? props.variant === 'list',
)

const text = computed(() => {
  const base = props.useDisplayName ? meta.value.displayName : meta.value.badgeLabel
  return props.suffix ? `${base} ${props.suffix}` : base
})

const visible = computed(
  () => Boolean(text.value) && !(props.variant === 'card' && meta.value.hideCardBadge),
)
</script>

<template>
  <span
    v-if="visible"
    :class="[
      meta.badgeClass,
      variant === 'card'
        ? 'inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[10px] font-bold'
        : 'inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[11px] font-semibold shrink-0',
    ]"
    :title="meta.title"
    :data-testid="testId"
  >
    <component
      :is="meta.icon"
      v-if="effectiveShowIcon"
      class="w-3 h-3 shrink-0"
      aria-hidden="true"
    />
    <span>{{ text }}</span>
  </span>
</template>
