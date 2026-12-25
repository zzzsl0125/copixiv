<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import BaseModal from '../ui/BaseModal.vue'
import AppInput from '../ui/AppInput.vue'
import AppCheckbox from '../ui/AppCheckbox.vue'
import { tagAliasApi, getApiErrorMessage } from '../../api'
import { useToast } from '../../composables'
import type { TagAliasSuggest } from '../../types'

const props = defineProps<{
  isOpen: boolean
  targetTag?: string
}>()

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'updated'): void
}>()

const toast = useToast()
const loading = ref(false)
const saving = ref(false)
const suggestions = ref<TagAliasSuggest[]>([])
const currentOffset = ref(0)
const afterTag = ref<string | undefined>(undefined)
const skippedTargets = ref<Set<string>>(new Set())
const hasMore = ref(true)
const currentSuggestion = computed(() => suggestions.value[0] || null)
const selectedCandidates = ref<Set<number>>(new Set())
const customTarget = ref('')
const candidateFilter = ref('')

const filteredCandidates = computed(() => {
  const list = currentSuggestion.value?.candidates ?? []
  const q = candidateFilter.value.trim().toLowerCase()
  if (!q) return list
  return list.filter((c) => c.name.toLowerCase().includes(q))
})

const allVisibleSelected = computed(
  () =>
    filteredCandidates.value.length > 0 &&
    filteredCandidates.value.every((c) => selectedCandidates.value.has(c.id)),
)

const selectedCandidateNames = computed(() => {
  if (!currentSuggestion.value) return []
  return currentSuggestion.value.candidates
    .filter((c) => selectedCandidates.value.has(c.id))
    .map((c) => c.name)
})

const trimmedCustomTarget = computed(() => customTarget.value.trim())

const customMergeSources = computed(() => {
  if (!currentSuggestion.value || !trimmedCustomTarget.value) return []
  const targetLower = trimmedCustomTarget.value.toLowerCase()
  const seen = new Set<string>()
  const sources: string[] = []
  for (const name of [currentSuggestion.value.target.name, ...selectedCandidateNames.value]) {
    const key = name.toLowerCase()
    if (key === targetLower || seen.has(key)) continue
    seen.add(key)
    sources.push(name)
  }
  return sources
})

const canSubmit = computed(() => {
  if (!currentSuggestion.value) return false
  if (trimmedCustomTarget.value) {
    return customMergeSources.value.length > 0
  }
  return selectedCandidates.value.size > 0
})

const resetForm = () => {
  selectedCandidates.value = new Set()
  customTarget.value = ''
  candidateFilter.value = ''
}

const fetchSuggestions = async () => {
  if (loading.value) return
  loading.value = true
  try {
    const excludeTargets = Array.from(skippedTargets.value)
    const data =
      afterTag.value || excludeTargets.length > 0
        ? await tagAliasApi.suggestTagAliases(5, currentOffset.value, props.targetTag, {
            afterTag: afterTag.value,
            excludeTargets: excludeTargets.length > 0 ? excludeTargets : undefined,
          })
        : await tagAliasApi.suggestTagAliases(5, currentOffset.value, props.targetTag)
    suggestions.value = data.items
    const nextAfter = data.next_after_tag ?? undefined
    const nextCursor = data.next_cursor ?? null
    afterTag.value = nextAfter
    currentOffset.value = nextAfter ? 0 : (nextCursor ?? 0)
    hasMore.value = Boolean(nextAfter) || nextCursor !== null
    resetForm()
  } catch (err: unknown) {
    toast.error(getApiErrorMessage(err, '别名建议加载失败'))
  } finally {
    loading.value = false
  }
}

const initSession = () => {
  suggestions.value = []
  currentOffset.value = 0
  afterTag.value = undefined
  skippedTargets.value = new Set()
  hasMore.value = true
  resetForm()
  void fetchSuggestions()
}

watch(
  () => [props.isOpen, props.targetTag] as const,
  ([newOpen, newTarget], oldVal) => {
    const [oldOpen, oldTarget] = oldVal ?? [false, undefined]
    if (newOpen && (!oldOpen || newTarget !== oldTarget)) {
      initSession()
    }
  },
)

const handleSkip = () => {
  if (currentSuggestion.value) {
    const nextSkipped = new Set(skippedTargets.value)
    nextSkipped.add(currentSuggestion.value.target.name)
    skippedTargets.value = nextSkipped
  }
  suggestions.value.shift()
  resetForm()
  if (suggestions.value.length === 0) {
    if (props.targetTag) emit('close')
    else if (hasMore.value) void fetchSuggestions()
  }
}

const handleSave = async () => {
  if (!currentSuggestion.value || !canSubmit.value) return
  saving.value = true
  try {
    const targetTag = currentSuggestion.value.target.name
    let mutated = false
    if (trimmedCustomTarget.value) {
      if (customMergeSources.value.length > 0) {
        await tagAliasApi.createTagAliasesBatch(customMergeSources.value, trimmedCustomTarget.value)
        mutated = true
      }
    } else if (selectedCandidateNames.value.length > 0) {
      await tagAliasApi.createTagAliasesBatch(selectedCandidateNames.value, targetTag)
      mutated = true
    }

    if (mutated) {
      emit('updated')
      if (props.targetTag) {
        emit('close')
        return
      }
      // Always refetch fresh suggestions after mutating aliases so we never serve stale
      // in-memory suggestions or lose track of skipped targets.
      currentOffset.value = 0
      afterTag.value = undefined
      hasMore.value = true
      suggestions.value = []
      resetForm()
      await fetchSuggestions()
    }
  } catch (err: unknown) {
    toast.error(getApiErrorMessage(err, '保存失败'))
  } finally {
    saving.value = false
  }
}

const toggleCandidate = (id: number) => {
  const newSet = new Set(selectedCandidates.value)
  if (newSet.has(id)) newSet.delete(id)
  else newSet.add(id)
  selectedCandidates.value = newSet
}

const toggleSelectAllVisible = () => {
  const newSet = new Set(selectedCandidates.value)
  if (allVisibleSelected.value) {
    for (const cand of filteredCandidates.value) {
      newSet.delete(cand.id)
    }
  } else {
    for (const cand of filteredCandidates.value) {
      newSet.add(cand.id)
    }
  }
  selectedCandidates.value = newSet
}
</script>

<template>
  <BaseModal
    :is-open="isOpen"
    title="别名映射建议"
    :loading="saving"
    :confirm-disabled="!canSubmit"
    @close="$emit('close')"
    @confirm="handleSave"
    confirm-text="保存并继续"
  >
    <div v-if="loading && suggestions.length === 0" class="py-8 text-center text-gray-500">
      正在加载建议...
    </div>
    <div v-else-if="!currentSuggestion" class="py-8 text-center text-gray-500">
      没有更多建议了。
    </div>
    <div v-else class="space-y-6">
      <div class="bg-blue-50 p-4 rounded-md">
        <div class="text-lg font-bold text-blue-900">
          {{ currentSuggestion.target.name }}
          <span class="text-sm font-normal text-blue-700 ml-2">
            (引用次数: {{ currentSuggestion.target.reference_count }})
          </span>
        </div>
      </div>

      <div class="space-y-3">
        <h3 class="text-sm font-medium text-red-800 mb-1">
          注意，一旦设置别名，候选的标签将被修改且将无法回溯。
        </h3>
        <div class="flex items-center justify-between gap-2">
          <h4 class="text-sm font-medium text-gray-900">
            选项 1: 将以下候选标签作为当前标签的别名
          </h4>
          <div class="flex items-center gap-2 shrink-0">
            <span class="text-xs text-gray-500">
              已选 {{ selectedCandidates.size }} / {{ currentSuggestion.candidates.length }}
            </span>
            <button
              v-if="filteredCandidates.length > 0"
              type="button"
              data-testid="toggle-select-all-candidates"
              class="text-xs font-medium text-blue-600 hover:text-blue-800 cursor-pointer"
              @click="toggleSelectAllVisible"
            >
              {{ allVisibleSelected ? '取消全选' : '全选' }}
            </button>
          </div>
        </div>

        <input
          v-if="currentSuggestion.candidates.length > 8"
          v-model="candidateFilter"
          type="text"
          placeholder="筛选候选标签..."
          data-testid="candidate-filter-input"
          class="block w-full px-2.5 py-1.5 text-xs border border-gray-300 rounded-md focus:outline-none focus:ring-blue-500 focus:border-blue-500"
        />

        <div class="max-h-60 overflow-y-auto border border-gray-200 rounded-md p-2 space-y-2">
          <label
            v-for="cand in filteredCandidates"
            :key="cand.id"
            class="flex items-center space-x-3 p-2 hover:bg-gray-50 rounded cursor-pointer"
          >
            <AppCheckbox
              :model-value="selectedCandidates.has(cand.id)"
              @update:model-value="toggleCandidate(cand.id)"
            />
            <span class="text-sm text-gray-900 flex-1">{{ cand.name }}</span>
            <span class="text-xs text-gray-500">引用: {{ cand.reference_count }}</span>
          </label>
          <div
            v-if="filteredCandidates.length === 0"
            class="py-4 text-center text-xs text-gray-400"
          >
            没有匹配的候选标签
          </div>
        </div>
      </div>

      <div class="relative">
        <div class="absolute inset-0 flex items-center" aria-hidden="true">
          <div class="w-full border-t border-gray-300"></div>
        </div>
        <div class="relative flex justify-center">
          <span class="px-2 bg-white text-sm text-gray-500">或者</span>
        </div>
      </div>

      <div class="space-y-2">
        <h4 class="text-sm font-medium text-gray-900">选项 2: 合并到自定义目标标签</h4>
        <AppInput
          v-model="customTarget"
          label="目标标签名称"
          placeholder="留空则使用选项 1"
        />
        <p
          v-if="trimmedCustomTarget && customMergeSources.length > 0"
          data-testid="custom-merge-preview"
          class="text-xs font-medium text-indigo-700 bg-indigo-50 border border-indigo-100 rounded px-2.5 py-1.5"
        >
          将合并 [{{ customMergeSources.join(', ') }}] → {{ trimmedCustomTarget }}
        </p>
        <p
          v-else-if="trimmedCustomTarget"
          class="text-xs text-amber-700"
        >
          目标标签与当前标签相同，请勾选候选标签或输入不同的目标标签。
        </p>
        <p v-else class="text-xs text-gray-500">
          填写目标标签后，将把当前标签及选项 1 中已勾选的候选标签一并合并到该目标标签。
        </p>
      </div>
    </div>

    <!-- 次要动作：「跳过」不该和「保存并继续」并排抢注意力 —— BaseModal 把本 slot 放在
         footer DOM 末位，row-reverse 下渲染在最左（左下角）：跳过 / 取消 / 保存并继续。
         与「取消」的间距由 cancel 的 sm:ml-3 给，这里因此不带左边距。 -->
    <template #extra-buttons>
      <button
        v-if="currentSuggestion"
        type="button"
        @click="handleSkip"
        class="mt-3 w-full inline-flex justify-center rounded-md border border-gray-300 shadow-sm px-4 py-2 bg-white text-base font-medium text-gray-700 hover:bg-gray-50 focus:outline-none focus:ring-2 focus:ring-offset-2 focus:ring-blue-500 sm:mt-0 sm:w-auto sm:text-sm transition-colors cursor-pointer"
      >
        跳过
      </button>
    </template>
  </BaseModal>
</template>
