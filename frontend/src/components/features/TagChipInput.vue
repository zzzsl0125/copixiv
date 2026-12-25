<script setup lang="ts">
import { computed, onBeforeUnmount, ref } from 'vue'
import { tagsApi } from '../../api'
import type { TagSummaryItem } from '../../types/tags'
import FormField from '../ui/FormField.vue'

const props = withDefaults(
  defineProps<{
    modelValue: string[]
    label?: string
    placeholder?: string
    mode?: 'chips' | 'live'
    helperText?: string
    inputTestId?: string
    tagsTestId?: string
    tagRemoveTestIdPrefix?: string
    disabled?: boolean
    autocomplete?: boolean
  }>(),
  {
    label: '标签',
    mode: 'chips',
    disabled: false,
    autocomplete: true,
  },
)

const emit = defineEmits<{
  'update:modelValue': [tags: string[]]
}>()

const rawInput = ref('')
const focused = ref(false)
const dropdownOpen = ref(false)
const suggestions = ref<TagSummaryItem[]>([])
const activeIndex = ref(-1)

let debounceTimer: ReturnType<typeof setTimeout> | null = null
let abortCtrl: AbortController | null = null

// Do NOT split on spaces so multi-word tags like "sci-fi sf" stay intact.
const TAG_SPLIT_PATTERN = /[,，|/#、\\\n]+/
const AUTOCOMPLETE_DEBOUNCE_MS = 180

const currentQuerySegment = computed(() => {
  const parts = rawInput.value.split(TAG_SPLIT_PATTERN)
  return (parts[parts.length - 1] ?? '').trim()
})

const existingTagKeys = computed(() => {
  if (props.mode === 'chips') {
    return new Set(props.modelValue.map((t) => t.toLowerCase()))
  }
  const parts = rawInput.value.split(TAG_SPLIT_PATTERN)
  const prior = parts.slice(0, -1).map((p) => p.trim().toLowerCase()).filter(Boolean)
  return new Set(prior)
})

const visibleSuggestions = computed(() =>
  suggestions.value.filter((item) => !existingTagKeys.value.has(item.name.toLowerCase())),
)

const showDropdown = computed(
  () =>
    props.autocomplete &&
    !props.disabled &&
    focused.value &&
    dropdownOpen.value &&
    visibleSuggestions.value.length > 0,
)

function cancelPendingAutocomplete() {
  if (debounceTimer !== null) {
    clearTimeout(debounceTimer)
    debounceTimer = null
  }
  if (abortCtrl) {
    abortCtrl.abort()
    abortCtrl = null
  }
}

function closeDropdown() {
  dropdownOpen.value = false
  activeIndex.value = -1
}

async function fetchSuggestions(query: string) {
  if (!props.autocomplete || props.disabled || !focused.value) return
  if (typeof tagsApi?.listTags !== 'function') return

  abortCtrl?.abort()
  const ctrl = new AbortController()
  abortCtrl = ctrl

  try {
    const res = await tagsApi.listTags({ q: query || undefined, limit: 12 }, ctrl.signal)
    if (ctrl.signal.aborted || !focused.value) return
    suggestions.value = Array.isArray(res?.items) ? res.items : []
    dropdownOpen.value = suggestions.value.length > 0
    activeIndex.value = -1
  } catch {
    if (!ctrl.signal.aborted) {
      suggestions.value = []
      closeDropdown()
    }
  }
}

function scheduleAutocomplete() {
  cancelPendingAutocomplete()
  if (!props.autocomplete || props.disabled || !focused.value) return
  const q = currentQuerySegment.value
  debounceTimer = setTimeout(() => {
    debounceTimer = null
    void fetchSuggestions(q)
  }, AUTOCOMPLETE_DEBOUNCE_MS)
}

function parseLiveInput(value: string) {
  const seen = new Set<string>()
  const unique: string[] = []
  for (const raw of value.split(TAG_SPLIT_PATTERN)) {
    const part = raw.trim()
    if (!part) continue
    const key = part.toLowerCase()
    if (seen.has(key)) continue
    seen.add(key)
    unique.push(part)
  }
  emit('update:modelValue', unique)
}

function onInput(event: Event) {
  if (props.disabled) return
  const next = (event.target as HTMLInputElement).value
  rawInput.value = next
  activeIndex.value = -1
  if (props.mode === 'live') {
    parseLiveInput(next)
  }
  if (focused.value && props.autocomplete) {
    scheduleAutocomplete()
  }
}

function onFocus() {
  if (props.disabled) return
  focused.value = true
  if (props.autocomplete) {
    scheduleAutocomplete()
  }
}

function onBlur() {
  focused.value = false
  cancelPendingAutocomplete()
  closeDropdown()
  commitChipInput()
}

function commitChipInput() {
  if (props.disabled || props.mode !== 'chips') return
  const parts = rawInput.value
    .split(TAG_SPLIT_PATTERN)
    .map((t) => t.trim())
    .filter(Boolean)
  if (parts.length === 0) return

  const seen = new Set(props.modelValue.map((t) => t.toLowerCase()))
  const next = [...props.modelValue]
  for (const part of parts) {
    if (seen.has(part.toLowerCase())) continue
    seen.add(part.toLowerCase())
    next.push(part)
  }
  emit('update:modelValue', next)
  rawInput.value = ''
}

function selectSuggestion(item: TagSummaryItem) {
  if (props.disabled) return
  cancelPendingAutocomplete()

  if (props.mode === 'chips') {
    const parts = rawInput.value.split(TAG_SPLIT_PATTERN)
    const priorParts = parts
      .slice(0, -1)
      .map((p) => p.trim())
      .filter(Boolean)
    const seen = new Set(props.modelValue.map((t) => t.toLowerCase()))
    const next = [...props.modelValue]
    for (const part of [...priorParts, item.name]) {
      const key = part.toLowerCase()
      if (seen.has(key)) continue
      seen.add(key)
      next.push(part)
    }
    emit('update:modelValue', next)
    rawInput.value = ''
    closeDropdown()
  } else {
    const match = rawInput.value.match(/^(.*[,，|/#、\\\n])([^,，|/#、\\\n]*)$/)
    rawInput.value = match ? `${match[1]} ${item.name}` : item.name
    parseLiveInput(rawInput.value)
    closeDropdown()
  }
}

function onKeydown(event: KeyboardEvent) {
  if (props.disabled) return

  if (event.key === 'ArrowDown') {
    if (showDropdown.value && visibleSuggestions.value.length > 0) {
      event.preventDefault()
      activeIndex.value = (activeIndex.value + 1) % visibleSuggestions.value.length
    }
    return
  }

  if (event.key === 'ArrowUp') {
    if (showDropdown.value && visibleSuggestions.value.length > 0) {
      event.preventDefault()
      activeIndex.value =
        activeIndex.value <= 0 ? visibleSuggestions.value.length - 1 : activeIndex.value - 1
    }
    return
  }

  if (event.key === 'Escape') {
    if (showDropdown.value) {
      event.preventDefault()
      event.stopPropagation()
      closeDropdown()
    }
    return
  }

  if (event.key === 'Enter') {
    if (showDropdown.value && activeIndex.value >= 0) {
      const selected = visibleSuggestions.value[activeIndex.value]
      if (selected) {
        event.preventDefault()
        selectSuggestion(selected)
        return
      }
    }
    if (props.mode === 'chips') {
      event.preventDefault()
      commitChipInput()
    }
  }
}

function removeTag(tag: string) {
  if (props.disabled) return
  emit(
    'update:modelValue',
    props.modelValue.filter((t) => t !== tag),
  )
}

const hasDraft = computed(() => props.mode === 'chips' && rawInput.value.trim().length > 0)

function reset() {
  rawInput.value = ''
  cancelPendingAutocomplete()
  suggestions.value = []
  closeDropdown()
  if (props.mode === 'live') {
    emit('update:modelValue', [])
  }
}

function flush() {
  commitChipInput()
}

onBeforeUnmount(() => {
  cancelPendingAutocomplete()
})

defineExpose({ reset, flush, hasDraft })
</script>

<template>
  <FormField :label="label">
    <template #default="{ id }">
      <div
        v-if="mode === 'chips' && modelValue.length"
        class="mt-1 mb-2 flex flex-wrap gap-1"
        :data-testid="tagsTestId"
      >
        <span
          v-for="tag in modelValue"
          :key="tag"
          class="inline-flex items-center gap-1 px-2 py-0.5 rounded text-xs font-medium bg-blue-50 text-blue-700"
        >
          {{ tag }}
          <button
            type="button"
            :disabled="disabled"
            class="text-blue-400 hover:text-blue-700 cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed"
            :aria-label="`删除标签 ${tag}`"
            :data-testid="tagRemoveTestIdPrefix ? `${tagRemoveTestIdPrefix}${tag}` : undefined"
            @click="removeTag(tag)"
          >
            ×
          </button>
        </span>
      </div>

      <div class="relative">
        <input
          :id="id"
          :value="rawInput"
          type="text"
          autocomplete="off"
          :disabled="disabled"
          :placeholder="placeholder"
          :data-testid="inputTestId"
          :aria-expanded="showDropdown ? 'true' : 'false'"
          aria-autocomplete="list"
          class="mt-1 block w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500 sm:text-sm disabled:bg-gray-100 disabled:text-gray-500 disabled:cursor-not-allowed"
          @focus="onFocus"
          @blur="onBlur"
          @input="onInput"
          @keydown="onKeydown"
        />

        <ul
          v-if="showDropdown"
          role="listbox"
          data-testid="tag-autocomplete-dropdown"
          class="absolute z-30 mt-1 w-full bg-white border border-gray-200 rounded-md shadow-lg max-h-56 overflow-y-auto py-1 text-xs"
        >
          <li
            v-for="(item, idx) in visibleSuggestions"
            :key="item.name"
            role="option"
            :aria-selected="idx === activeIndex"
            data-testid="tag-autocomplete-option"
            class="px-3 py-1.5 flex items-center justify-between gap-2 cursor-pointer"
            :class="idx === activeIndex ? 'bg-blue-50 text-blue-900' : 'hover:bg-gray-50 text-gray-900'"
            @mousedown.prevent="selectSuggestion(item)"
            @mouseenter="activeIndex = idx"
          >
            <span class="truncate font-medium">{{ item.name }}</span>
            <span class="shrink-0 inline-flex items-center gap-1.5">
              <span
                v-if="item.preference === 'favourite'"
                class="px-1.5 py-0.5 rounded text-[11px] font-medium bg-blue-50 text-blue-700 border border-blue-200"
              >
                喜爱
              </span>
              <span
                v-else-if="item.preference === 'blocked'"
                class="px-1.5 py-0.5 rounded text-[11px] font-medium bg-red-50 text-red-700 border border-red-200"
              >
                厌恶
              </span>
              <span class="text-gray-400 tabular-nums">{{ item.reference_count }}</span>
            </span>
          </li>
        </ul>
      </div>

      <template v-if="mode === 'live'">
        <p v-if="modelValue.length > 0" class="mt-2 flex flex-wrap gap-1" :data-testid="tagsTestId">
          <span
            v-for="tag in modelValue"
            :key="tag"
            class="inline-flex items-center px-2 py-0.5 rounded text-xs font-medium bg-blue-50 text-blue-700"
          >
            {{ tag }}
          </span>
          <span class="text-xs text-gray-400 self-center">共 {{ modelValue.length }} 个</span>
        </p>
        <p v-else-if="helperText" class="mt-1 text-xs text-gray-400">{{ helperText }}</p>
      </template>
    </template>
  </FormField>
</template>
