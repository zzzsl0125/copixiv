<script setup lang="ts" generic="T extends string = string">
import { computed, onBeforeUpdate, ref, type Component } from 'vue'

export interface SegmentedOption<T extends string = string> {
  value: T
  label: string
  icon?: Component
  disabled?: boolean
  testId?: string
  title?: string
}

const props = withDefaults(
  defineProps<{
    modelValue: T | undefined
    options: readonly SegmentedOption<T>[]
    ariaLabel?: string
    testId?: string
    disabled?: boolean
    size?: 'sm' | 'md'
  }>(),
  {
    disabled: false,
    size: 'md',
  },
)

const emit = defineEmits<{
  'update:modelValue': [value: T]
  select: [value: T]
}>()

defineSlots<{
  option?: (props: { option: SegmentedOption<T>; active: boolean }) => unknown
}>()

const buttonRefs = ref<(HTMLButtonElement | null)[]>([])

onBeforeUpdate(() => {
  buttonRefs.value = []
})

const setButtonRef = (el: unknown, idx: number) => {
  buttonRefs.value[idx] = el instanceof HTMLElement ? (el as HTMLButtonElement) : null
}

const optionCount = computed(() => Math.max(props.options.length, 1))
const segmentWidthPercent = computed(() => 100 / optionCount.value)

const matchedIndex = computed(() =>
  props.modelValue === undefined
    ? -1
    : props.options.findIndex((opt) => opt.value === props.modelValue),
)

const hasSelection = computed(() => matchedIndex.value >= 0)
const activeLeftPercent = computed(() =>
  matchedIndex.value >= 0 ? (matchedIndex.value / optionCount.value) * 100 : 0,
)

const isOptionDisabled = (opt: SegmentedOption<T>): boolean =>
  Boolean(props.disabled || opt.disabled)

const firstEnabledIndex = computed(() =>
  props.disabled ? -1 : props.options.findIndex((opt) => !opt.disabled),
)

const isTabStop = (idx: number): boolean => {
  const opt = props.options[idx]
  if (!opt || isOptionDisabled(opt)) return false
  if (hasSelection.value) {
    const selectedOpt = props.options[matchedIndex.value]
    if (selectedOpt && !isOptionDisabled(selectedOpt)) {
      return matchedIndex.value === idx
    }
  }
  return firstEnabledIndex.value === idx
}

const isDividerVisible = (seamIndex: number): boolean => {
  if (!hasSelection.value) return true
  return seamIndex !== matchedIndex.value && seamIndex !== matchedIndex.value + 1
}

const selectOption = (opt: SegmentedOption<T>) => {
  if (isOptionDisabled(opt)) return
  if (opt.value !== props.modelValue) {
    emit('update:modelValue', opt.value)
  }
  emit('select', opt.value)
}

const findNextEnabledIndex = (fromIndex: number, step: 1 | -1): number => {
  const len = props.options.length
  if (len === 0 || props.disabled) return -1
  for (let offset = 1; offset <= len; offset++) {
    const candidate = (((fromIndex + step * offset) % len) + len) % len
    const opt = props.options[candidate]
    if (opt && !opt.disabled) return candidate
  }
  return -1
}

const handleKeyDown = (e: KeyboardEvent) => {
  if (props.options.length === 0 || props.disabled) return

  let targetIdx = -1
  if (e.key === 'ArrowRight' || e.key === 'ArrowDown') {
    const startIdx = hasSelection.value ? matchedIndex.value : -1
    targetIdx = findNextEnabledIndex(startIdx, 1)
  } else if (e.key === 'ArrowLeft' || e.key === 'ArrowUp') {
    const startIdx = hasSelection.value ? matchedIndex.value : 0
    targetIdx = findNextEnabledIndex(startIdx, -1)
  } else if (e.key === 'Home') {
    targetIdx = findNextEnabledIndex(-1, 1)
  } else if (e.key === 'End') {
    targetIdx = findNextEnabledIndex(0, -1)
  } else {
    return
  }

  if (targetIdx < 0) return
  e.preventDefault()
  const targetOpt = props.options[targetIdx]
  if (!targetOpt) return
  buttonRefs.value[targetIdx]?.focus()
  if (targetIdx !== matchedIndex.value) {
    selectOption(targetOpt)
  }
}
</script>

<template>
  <div
    :data-testid="testId"
    role="radiogroup"
    :aria-label="ariaLabel"
    :aria-disabled="disabled ? 'true' : undefined"
    class="relative bg-gray-100/90 p-1 rounded-lg select-none"
    @keydown="handleKeyDown"
  >
    <div class="relative">
      <!-- Subtle vertical dividers, hidden adjacent to the active segment -->
      <span
        v-for="seamIdx in Math.max(optionCount - 1, 0)"
        :key="seamIdx"
        aria-hidden="true"
        class="pointer-events-none absolute top-1/2 -translate-y-1/2 -translate-x-1/2 z-10 h-3.5 w-px bg-gray-300/75 transition-opacity duration-150"
        :class="isDividerVisible(seamIdx) ? 'opacity-100' : 'opacity-0'"
        :style="{ left: `${(seamIdx / optionCount) * 100}%` }"
      />

      <!-- Sliding active white indicator pill -->
      <div
        v-if="hasSelection"
        :data-testid="testId ? `${testId}-indicator` : undefined"
        aria-hidden="true"
        class="pointer-events-none absolute inset-y-0 z-10 rounded-md bg-white shadow-xs transition-[left,width] duration-150 ease-out"
        :style="{ left: `${activeLeftPercent}%`, width: `${segmentWidthPercent}%` }"
      />

      <!-- Equal-width option buttons -->
      <div
        class="relative z-20 grid"
        :style="{ gridTemplateColumns: `repeat(${optionCount}, minmax(0, 1fr))` }"
      >
        <button
          v-for="(opt, idx) in options"
          :key="opt.value"
          :ref="(el) => setButtonRef(el, idx)"
          type="button"
          role="radio"
          :aria-checked="matchedIndex === idx"
          :value="opt.value"
          :disabled="isOptionDisabled(opt)"
          :title="opt.title"
          :tabindex="isTabStop(idx) ? 0 : -1"
          :data-testid="opt.testId ?? (testId ? `${testId}-opt-${opt.value}` : undefined)"
          class="relative inline-flex items-center justify-center gap-1.5 rounded-md whitespace-nowrap transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-gray-400 disabled:opacity-40 disabled:cursor-not-allowed"
          :class="[
            size === 'sm' ? 'py-1 px-2 text-xs' : 'py-1.5 px-2 text-xs',
            matchedIndex === idx
              ? 'text-gray-900 font-semibold'
              : isOptionDisabled(opt)
                ? 'text-gray-500 font-medium'
                : 'text-gray-600 hover:text-gray-900 hover:bg-gray-200/60 font-medium',
            !isOptionDisabled(opt) ? 'cursor-pointer' : '',
          ]"
          @click="selectOption(opt)"
        >
          <slot name="option" :option="opt" :active="matchedIndex === idx">
            <component :is="opt.icon" v-if="opt.icon" class="w-3.5 h-3.5 shrink-0" />
            <span>{{ opt.label }}</span>
          </slot>
        </button>
      </div>
    </div>
  </div>
</template>
