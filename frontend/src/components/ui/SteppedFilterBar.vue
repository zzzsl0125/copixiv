<script setup lang="ts">
import { computed, onBeforeUnmount, ref } from 'vue'

export interface SteppedOption {
  value: number
  label: string
  waterColor?: string
}

const props = defineProps<{
  label: string
  modelValue: number | undefined
  options: readonly SteppedOption[]
  testId?: string
}>()

const emit = defineEmits<{
  'update:modelValue': [value: number]
}>()

const DRAG_THRESHOLD_PX = 4

const railRef = ref<HTMLElement | null>(null)
const buttonRefs = ref<HTMLButtonElement[]>([])
const isDragging = ref(false)

let pointerActive = false
let activePointerId: number | null = null
let pointerStartX = 0
let suppressNextClick = false
let suppressTimer: ReturnType<typeof setTimeout> | null = null

const optionCount = computed(() => Math.max(props.options.length, 1))
const segmentWidthPercent = computed(() => 100 / optionCount.value)
const normalizedValue = computed(() => props.modelValue ?? 0)

const matchedIndex = computed(() =>
  props.options.findIndex((opt) => opt.value === normalizedValue.value),
)

const hasSelection = computed(() => matchedIndex.value >= 0)
const hasWater = computed(() => matchedIndex.value > 0)

const activeWaterColor = computed(() =>
  matchedIndex.value > 0 ? props.options[matchedIndex.value]?.waterColor : undefined,
)

const waterWidthPercent = computed(() =>
  matchedIndex.value >= 0 ? ((matchedIndex.value + 1) / optionCount.value) * 100 : 0,
)

const activeLeftPercent = computed(() =>
  matchedIndex.value >= 0 ? (matchedIndex.value / optionCount.value) * 100 : 0,
)

const isDividerVisible = (seamIndex: number): boolean => {
  if (!hasSelection.value) return true
  return seamIndex > matchedIndex.value + 1
}

const selectStopIndex = (index: number) => {
  if (props.options.length === 0) return
  const clamped = Math.max(0, Math.min(props.options.length - 1, index))
  const target = props.options[clamped]
  if (!target) return
  if (target.value !== props.modelValue) {
    emit('update:modelValue', target.value)
  }
}

const pickFromClientX = (clientX: number) => {
  const el = railRef.value
  if (!el || props.options.length === 0) return
  const rect = el.getBoundingClientRect()
  if (rect.width <= 0) return
  const ratio = Math.max(0, Math.min(1, (clientX - rect.left) / rect.width))
  const idx = Math.min(
    props.options.length - 1,
    Math.max(0, Math.floor(ratio * props.options.length)),
  )
  selectStopIndex(idx)
}

const clearSuppressTimer = () => {
  if (suppressTimer !== null) {
    clearTimeout(suppressTimer)
    suppressTimer = null
  }
}

const handlePointerDown = (e: PointerEvent) => {
  if (e.button !== 0 && e.pointerType === 'mouse') return
  pointerActive = true
  activePointerId = e.pointerId
  pointerStartX = e.clientX
  isDragging.value = false
  suppressNextClick = false
  clearSuppressTimer()
}

const handlePointerMove = (e: PointerEvent) => {
  if (!pointerActive || activePointerId !== e.pointerId) return
  if (!isDragging.value) {
    if (Math.abs(e.clientX - pointerStartX) < DRAG_THRESHOLD_PX) return
    isDragging.value = true
    const targetEl = e.currentTarget as HTMLElement | null
    try {
      targetEl?.setPointerCapture?.(e.pointerId)
    } catch {
      // Ignore if pointer capture is unavailable (e.g. jsdom synthetic events)
    }
  }
  pickFromClientX(e.clientX)
}

const handlePointerUp = (e: PointerEvent) => {
  if (!pointerActive || activePointerId !== e.pointerId) return
  pointerActive = false
  activePointerId = null

  if (isDragging.value) {
    isDragging.value = false
    suppressNextClick = true
    clearSuppressTimer()
    suppressTimer = setTimeout(() => {
      suppressNextClick = false
      suppressTimer = null
    }, 0)
    const targetEl = e.currentTarget as HTMLElement | null
    try {
      targetEl?.releasePointerCapture?.(e.pointerId)
    } catch {
      // Ignore if pointer capture wasn't active (e.g. jsdom synthetic events)
    }
    return
  }

  if (e.type === 'pointerup' && (e.target === e.currentTarget || e.target === railRef.value)) {
    pickFromClientX(e.clientX)
  }
}

const handleOptionClick = (idx: number) => {
  if (suppressNextClick) {
    suppressNextClick = false
    clearSuppressTimer()
    return
  }
  selectStopIndex(idx)
}

const findPrevOptionIndex = (val: number): number => {
  for (let i = props.options.length - 1; i >= 0; i--) {
    if (props.options[i]!.value < val) return i
  }
  return 0
}

const findNextOptionIndex = (val: number): number => {
  const idx = props.options.findIndex((o) => o.value > val)
  return idx >= 0 ? idx : props.options.length - 1
}

const handleKeyDown = (e: KeyboardEvent) => {
  if (props.options.length === 0) return
  let targetIdx: number | null = null

  if (e.key === 'ArrowRight' || e.key === 'ArrowUp') {
    targetIdx = hasSelection.value
      ? matchedIndex.value + 1
      : findNextOptionIndex(normalizedValue.value)
  } else if (e.key === 'ArrowLeft' || e.key === 'ArrowDown') {
    targetIdx = hasSelection.value
      ? matchedIndex.value - 1
      : findPrevOptionIndex(normalizedValue.value)
  } else if (e.key === 'Home') {
    targetIdx = 0
  } else if (e.key === 'End') {
    targetIdx = props.options.length - 1
  }

  if (targetIdx === null) return
  e.preventDefault()
  const clamped = Math.max(0, Math.min(props.options.length - 1, targetIdx))
  selectStopIndex(clamped)
  buttonRefs.value[clamped]?.focus()
}

onBeforeUnmount(() => {
  clearSuppressTimer()
})
</script>

<template>
  <div :data-testid="testId" class="space-y-1.5">
    <div class="flex items-center text-xs">
      <span class="inline-flex items-center gap-1.5 font-medium text-gray-700">
        <slot name="icon" />
        <span>{{ label }}</span>
      </span>
    </div>

    <div
      :data-testid="testId ? `${testId}-track` : undefined"
      role="group"
      :aria-label="label"
      class="relative bg-gray-100/90 p-1 rounded-lg select-none touch-pan-y"
      @pointerdown="handlePointerDown"
      @pointermove="handlePointerMove"
      @pointerup="handlePointerUp"
      @pointercancel="handlePointerUp"
      @keydown="handleKeyDown"
    >
      <div ref="railRef" class="relative">
        <!-- Layer 1: Continuous water-level band -->
        <div
          :data-testid="testId ? `${testId}-water` : undefined"
          aria-hidden="true"
          class="pointer-events-none absolute inset-y-0 left-0 z-0 rounded-md"
          :class="[
            isDragging
              ? 'transition-none'
              : 'transition-[width,opacity,background-color] duration-150 ease-out',
            activeWaterColor ? '' : 'bg-gray-300/65',
            hasWater ? 'opacity-100' : 'opacity-0',
          ]"
          :style="{
            width: `${waterWidthPercent}%`,
            ...(activeWaterColor ? { backgroundColor: activeWaterColor } : {}),
          }"
        />

        <!-- Layer 2: Subtle dry-area dividers -->
        <span
          v-for="seamIdx in Math.max(optionCount - 1, 0)"
          :key="seamIdx"
          aria-hidden="true"
          class="pointer-events-none absolute top-1/2 -translate-y-1/2 -translate-x-1/2 z-10 h-3.5 w-px bg-gray-300/75 transition-opacity duration-150"
          :class="isDividerVisible(seamIdx) ? 'opacity-100' : 'opacity-0'"
          :style="{ left: `${(seamIdx / optionCount) * 100}%` }"
        />

        <!-- Layer 3: Sliding active white card -->
        <div
          v-if="hasSelection"
          :data-testid="testId ? `${testId}-indicator` : undefined"
          aria-hidden="true"
          class="pointer-events-none absolute inset-y-0 z-10 rounded-md bg-white shadow-xs"
          :class="isDragging ? 'transition-none' : 'transition-[left,width] duration-150 ease-out'"
          :style="{ left: `${activeLeftPercent}%`, width: `${segmentWidthPercent}%` }"
        />

        <!-- Layer 4: Clickable option buttons -->
        <div
          class="relative z-20 grid"
          :style="{ gridTemplateColumns: `repeat(${optionCount}, minmax(0, 1fr))` }"
        >
          <button
            v-for="(opt, idx) in options"
            :key="opt.value"
            ref="buttonRefs"
            type="button"
            :data-testid="testId ? `${testId}-opt-${opt.value}` : undefined"
            :aria-pressed="matchedIndex === idx"
            class="relative py-1.5 rounded-md text-xs text-center tabular-nums transition-colors cursor-pointer focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-gray-400"
            :class="
              matchedIndex === idx
                ? 'text-gray-900 font-semibold'
                : hasWater && idx < matchedIndex
                  ? 'text-gray-700 hover:text-gray-900 hover:bg-black/5 font-medium'
                  : 'text-gray-500 hover:text-gray-900 hover:bg-gray-200/60 font-medium'
            "
            @click="handleOptionClick(idx)"
          >
            {{ opt.label }}
          </button>
        </div>
      </div>
    </div>
  </div>
</template>
