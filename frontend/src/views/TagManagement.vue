<script setup lang="ts">
import { computed, onBeforeUnmount, ref } from 'vue'
import { useRouter } from 'vue-router'
import { useQuery, useQueryClient } from '@tanstack/vue-query'
import { Search, Sparkles, X } from '@lucide/vue'
import {
  getApiErrorMessage,
  queryKeys,
  tagAliasApi,
  tagPreferenceApi,
  tagsApi,
} from '../api'
import { useConfirm, useSystem, useToast } from '../composables'
import type { TagAlias, TagPreference } from '../types'
import type { TagSummaryItem } from '../types/tags'
import PageHeader from '../components/features/PageHeader.vue'
import SectionHeader from '../components/features/SectionHeader.vue'
import DraggableTable, { type TableColumn } from '../components/features/DraggableTable.vue'
import BaseModal from '../components/ui/BaseModal.vue'
import AppSwitch from '../components/ui/AppSwitch.vue'
import ErrorAlert from '../components/ui/ErrorAlert.vue'
import AliasSuggestModal from '../components/features/AliasSuggestModal.vue'
import TagChipInput from '../components/features/TagChipInput.vue'
import FormField from '../components/ui/FormField.vue'

defineOptions({ inheritAttrs: false })
defineEmits<{ (e: 'toggle-sidebar'): void }>()

const router = useRouter()
const toast = useToast()
const { confirm } = useConfirm()
const queryClient = useQueryClient()
const { systemConfig, updateConfig, isUpdatingConfig } = useSystem()

const excludeBlocked = computed(() => systemConfig.value?.exclude_blocked_tag_novels ?? true)

async function toggleExclude(nextValue: boolean) {
  if (isUpdatingConfig.value) return
  try {
    const updated = await updateConfig({
      exclude_blocked_tag_novels: nextValue,
    })
    toast.success(
      updated.exclude_blocked_tag_novels
        ? '已开启：带厌恶标签的小说将从列表中排除'
        : '已关闭：带厌恶标签的小说将正常显示',
    )
  } catch (err: unknown) {
    toast.error(getApiErrorMessage(err, '设置保存失败'))
  }
}

const activeTab = ref<'favourite' | 'blocked' | 'alias'>('favourite')
const searchQuery = ref('')
const showModal = ref(false)
const showSuggestModal = ref(false)
const suggestTargetTag = ref<string | undefined>(undefined)
const saving = ref(false)
const switchingPrefId = ref<number | null>(null)

const currentTag = ref('')
const aliasTarget = ref('')
const aliasSources = ref<string[]>([])
const aliasSourcesInputRef = ref<InstanceType<typeof TagChipInput> | null>(null)
const isEditingAlias = ref(false)
const editingAliasOriginalTarget = ref('')

// Single-tag autocomplete state for Add Preference / Alias Target inputs in modal
const singleAutoField = ref<'pref' | 'aliasTarget' | null>(null)
const singleSuggestions = ref<TagSummaryItem[]>([])
const singleActiveIndex = ref(-1)
let singleAutoTimer: ReturnType<typeof setTimeout> | null = null
let singleAutoAbort: AbortController | null = null

function cancelSingleAutocomplete() {
  if (singleAutoTimer !== null) {
    clearTimeout(singleAutoTimer)
    singleAutoTimer = null
  }
  if (singleAutoAbort) {
    singleAutoAbort.abort()
    singleAutoAbort = null
  }
}

function closeSingleAutocomplete() {
  singleAutoField.value = null
  singleActiveIndex.value = -1
}

async function fetchSingleSuggestions(field: 'pref' | 'aliasTarget', q: string) {
  if (typeof tagsApi?.listTags !== 'function') return
  singleAutoAbort?.abort()
  const ctrl = new AbortController()
  singleAutoAbort = ctrl
  try {
    const res = await tagsApi.listTags({ q: q.trim() || undefined, limit: 10 }, ctrl.signal)
    if (ctrl.signal.aborted || singleAutoField.value !== field) return
    singleSuggestions.value = Array.isArray(res?.items) ? res.items : []
    singleActiveIndex.value = -1
  } catch {
    if (!ctrl.signal.aborted) {
      singleSuggestions.value = []
    }
  }
}

function scheduleSingleAutocomplete(field: 'pref' | 'aliasTarget', q: string) {
  cancelSingleAutocomplete()
  singleAutoField.value = field
  singleActiveIndex.value = -1
  singleAutoTimer = setTimeout(() => {
    singleAutoTimer = null
    void fetchSingleSuggestions(field, q)
  }, 180)
}

function selectSingleSuggestion(field: 'pref' | 'aliasTarget', item: TagSummaryItem) {
  if (field === 'pref') {
    currentTag.value = item.name
  } else {
    aliasTarget.value = item.name
  }
  closeSingleAutocomplete()
}

function onSingleInputKeydown(field: 'pref' | 'aliasTarget', event: KeyboardEvent) {
  const open = singleAutoField.value === field && singleSuggestions.value.length > 0
  if (!open) return
  if (event.key === 'ArrowDown') {
    event.preventDefault()
    singleActiveIndex.value = (singleActiveIndex.value + 1) % singleSuggestions.value.length
  } else if (event.key === 'ArrowUp') {
    event.preventDefault()
    singleActiveIndex.value =
      singleActiveIndex.value <= 0
        ? singleSuggestions.value.length - 1
        : singleActiveIndex.value - 1
  } else if (event.key === 'Escape') {
    event.preventDefault()
    event.stopPropagation()
    closeSingleAutocomplete()
  } else if (event.key === 'Enter' && singleActiveIndex.value >= 0) {
    const chosen = singleSuggestions.value[singleActiveIndex.value]
    if (chosen) {
      event.preventDefault()
      selectSingleSuggestion(field, chosen)
    }
  }
}

onBeforeUnmount(() => {
  cancelSingleAutocomplete()
})

const tagPrefsQuery = useQuery({
  queryKey: queryKeys.tagPreferences(),
  queryFn: ({ signal }) => tagPreferenceApi.getTagPreferences(signal),
})

const tagAliasesQuery = useQuery({
  queryKey: queryKeys.tagAliases(),
  queryFn: ({ signal }) => tagAliasApi.getTagAliases(signal),
  enabled: computed(() => activeTab.value === 'alias'),
})

// Auxiliary query to display live reference counts next to alias targets without
// impacting primary error or loading states if unavailable.
const aliasTargetCountsQuery = useQuery({
  queryKey: queryKeys.tagsList({ limit: 200, sort: 'count' }),
  queryFn: async ({ signal }) => {
    if (typeof tagsApi?.listTags !== 'function') return { items: [], total: 0 }
    try {
      return await tagsApi.listTags({ limit: 200, sort: 'count' }, signal)
    } catch {
      return { items: [], total: 0 }
    }
  },
  enabled: computed(() => activeTab.value === 'alias'),
  staleTime: 30_000,
})

const activeError = computed(() => {
  const err = activeTab.value === 'alias' ? tagAliasesQuery.error.value : tagPrefsQuery.error.value
  return err ? getApiErrorMessage(err, '标签/别名加载失败') : null
})

const allTags = computed<TagPreference[]>(() => tagPrefsQuery.data.value ?? [])
const allAliases = computed<TagAlias[]>(() => tagAliasesQuery.data.value ?? [])
const loading = computed(() =>
  activeTab.value === 'alias'
    ? tagAliasesQuery.isPending.value
    : tagPrefsQuery.isPending.value,
)
const refreshing = computed(() =>
  activeTab.value === 'alias'
    ? tagAliasesQuery.isFetching.value
    : tagPrefsQuery.isFetching.value,
)

const aliasTargetCountMap = computed(() => {
  const map = new Map<string, number>()
  for (const item of aliasTargetCountsQuery.data.value?.items ?? []) {
    map.set(item.name.toLowerCase(), item.reference_count)
  }
  return map
})

const aliasedTagSet = computed(() => {
  const set = new Set<string>()
  for (const alias of allAliases.value) {
    set.add(alias.source.toLowerCase())
    set.add(alias.target.toLowerCase())
  }
  return set
})

interface GroupedAlias {
  target: string
  sources: string[]
  aliases: TagAlias[]
}

const groupedAliases = computed<GroupedAlias[]>(() => {
  const map = new Map<string, TagAlias[]>()
  for (const alias of allAliases.value) {
    if (!map.has(alias.target)) map.set(alias.target, [])
    map.get(alias.target)!.push(alias)
  }
  return Array.from(map.entries()).map(([target, aliases]) => ({
    target,
    sources: aliases.map((a) => a.source),
    aliases,
  }))
})

const normalizedSearch = computed(() => searchQuery.value.trim().toLowerCase())

const filteredTags = computed(() => {
  const q = normalizedSearch.value
  return allTags.value
    .filter((t) => t.preference === activeTab.value)
    .filter((t) => !q || t.tag.toLowerCase().includes(q))
    .sort((a, b) => a.sort_index - b.sort_index)
})

const filteredAliasGroups = computed(() => {
  const q = normalizedSearch.value
  if (!q) return groupedAliases.value
  return groupedAliases.value.filter(
    (g) =>
      g.target.toLowerCase().includes(q) ||
      g.sources.some((s) => s.toLowerCase().includes(q)),
  )
})

function goToTag(tag: string) {
  void router?.push({ path: '/', query: { tags: [tag] } })
}

function openSuggestAll() {
  suggestTargetTag.value = undefined
  showSuggestModal.value = true
}

function openSuggestForTag(tag: string) {
  suggestTargetTag.value = tag
  showSuggestModal.value = true
}

function closeSuggestModal() {
  showSuggestModal.value = false
  suggestTargetTag.value = undefined
}

async function fetchData() {
  if (activeTab.value === 'alias') {
    await Promise.all([tagAliasesQuery.refetch(), aliasTargetCountsQuery.refetch()])
  } else {
    await tagPrefsQuery.refetch()
  }
}

async function invalidateAfterTagChange({
  prefs = false,
  aliases = false,
  novels = false,
}: {
  prefs?: boolean
  aliases?: boolean
  novels?: boolean
} = {}) {
  const tasks: Promise<void>[] = []
  if (prefs) tasks.push(queryClient.invalidateQueries({ queryKey: queryKeys.tagPreferences() }))
  if (aliases) {
    tasks.push(queryClient.invalidateQueries({ queryKey: queryKeys.tagAliases() }))
    tasks.push(queryClient.invalidateQueries({ queryKey: queryKeys.tagsAll() }))
  }
  if (novels) tasks.push(queryClient.invalidateQueries({ queryKey: queryKeys.novelsAll() }))
  await Promise.all(tasks)
}

async function saveTag() {
  if (saving.value) return
  if (activeTab.value === 'alias') {
    aliasSourcesInputRef.value?.flush()
    const newSources = aliasSources.value.map((s) => s.trim()).filter(Boolean)
    const target = aliasTarget.value.trim()
    if (!target || newSources.length === 0) {
      toast.warning('请填写聚合标签和至少一个原标签')
      return
    }
    saving.value = true
    try {
      if (isEditingAlias.value) {
        const existingGroup = groupedAliases.value.find(
          (g) => g.target === editingAliasOriginalTarget.value,
        )
        if (!existingGroup) {
          toast.error('未找到原别名分组，请刷新后重试')
          return
        }
        await tagAliasApi.replaceTagAliasGroup(
          editingAliasOriginalTarget.value,
          target,
          newSources,
        )
      } else {
        await tagAliasApi.createTagAliasesBatch(newSources, target)
      }
      await invalidateAfterTagChange({ prefs: true, aliases: true, novels: true })
      closeModal()
    } catch (err: unknown) {
      toast.error(getApiErrorMessage(err, '保存失败'))
    } finally {
      saving.value = false
    }
  } else {
    const tag = currentTag.value.trim()
    if (!tag) {
      toast.warning('请输入标签名称')
      return
    }
    saving.value = true
    const pref = activeTab.value as 'favourite' | 'blocked'
    try {
      await tagPreferenceApi.setTagPreference(tag, pref)
      await invalidateAfterTagChange({ prefs: true, novels: pref === 'blocked' })
      closeModal()
    } catch (err: unknown) {
      toast.error(getApiErrorMessage(err, '添加失败'))
    } finally {
      saving.value = false
    }
  }
}

async function switchPreference(tag: TagPreference) {
  if (switchingPrefId.value !== null) return
  const nextPref = tag.preference === 'favourite' ? 'blocked' : 'favourite'
  switchingPrefId.value = tag.id
  try {
    await tagPreferenceApi.updateTagPreference(tag.id, nextPref)
    await invalidateAfterTagChange({ prefs: true, novels: true })
    toast.success(
      nextPref === 'blocked'
        ? `已将「${tag.tag}」切换为厌恶标签`
        : `已将「${tag.tag}」切换为喜爱标签`,
    )
  } catch (err: unknown) {
    toast.error(getApiErrorMessage(err, '切换标签偏好失败'))
  } finally {
    switchingPrefId.value = null
  }
}

async function removeTag(tag: TagPreference) {
  const confirmed = await confirm({
    title: '删除标签',
    description: `确定要删除标签 "${tag.tag}" 吗？`,
    confirmText: '确认删除',
    variant: 'danger',
  })
  if (!confirmed) return
  try {
    await tagPreferenceApi.deleteTagPreference(tag.id)
    await invalidateAfterTagChange({ prefs: true, novels: tag.preference === 'blocked' })
  } catch (err: unknown) {
    toast.error(getApiErrorMessage(err, '删除失败'))
  }
}

async function removeAliasGroup(group: GroupedAlias) {
  const confirmed = await confirm({
    title: '删除别名映射',
    description: `确定要删除聚合标签 "${group.target}" 下的所有别名映射吗？`,
    confirmText: '确认删除',
    variant: 'danger',
  })
  if (!confirmed) return
  try {
    await tagAliasApi.deleteTagAliasGroup(group.target)
    await invalidateAfterTagChange({ prefs: true, aliases: true, novels: true })
  } catch (err: unknown) {
    toast.error(getApiErrorMessage(err, '删除失败'))
  }
}

async function onDragEnd(updatedPrefTags: TagPreference[]) {
  if (activeTab.value === 'alias' || normalizedSearch.value) return
  const preference = activeTab.value as 'favourite' | 'blocked'
  const otherTags = allTags.value
    .filter((t) => t.preference !== preference)
    .sort((a, b) => a.sort_index - b.sort_index)
  const newOrderedTags = (
    preference === 'favourite'
      ? [...updatedPrefTags, ...otherTags]
      : [...otherTags, ...updatedPrefTags]
  ).map((t, idx) => ({ ...t, sort_index: idx }))
  queryClient.setQueryData(queryKeys.tagPreferences(), newOrderedTags)
  try {
    await tagPreferenceApi.reorderTagPreferences(newOrderedTags.map((t) => t.id))
  } catch (err: unknown) {
    toast.error(getApiErrorMessage(err, '排序失败'))
  } finally {
    await queryClient.invalidateQueries({ queryKey: queryKeys.tagPreferences() })
  }
}

const openModal = () => {
  currentTag.value = ''
  aliasTarget.value = ''
  aliasSources.value = []
  aliasSourcesInputRef.value?.reset()
  isEditingAlias.value = false
  editingAliasOriginalTarget.value = ''
  closeSingleAutocomplete()
  showModal.value = true
}

const openEditModal = (group: GroupedAlias) => {
  isEditingAlias.value = true
  editingAliasOriginalTarget.value = group.target
  aliasTarget.value = group.target
  aliasSources.value = [...group.sources]
  aliasSourcesInputRef.value?.reset()
  closeSingleAutocomplete()
  showModal.value = true
}

const closeModal = () => {
  showModal.value = false
  currentTag.value = ''
  aliasTarget.value = ''
  aliasSources.value = []
  aliasSourcesInputRef.value?.reset()
  isEditingAlias.value = false
  editingAliasOriginalTarget.value = ''
  cancelSingleAutocomplete()
  closeSingleAutocomplete()
}

const tagColumns: TableColumn[] = [
  { key: 'tag', label: '标签名称' },
  { key: 'actions', label: '操作', align: 'right' },
]
const aliasColumns: TableColumn[] = [
  { key: 'target', label: '聚合标签' },
  { key: 'sources', label: '原标签' },
  { key: 'actions', label: '操作', align: 'right' },
]
</script>

<template>
  <div class="flex-1 flex flex-col min-w-0 bg-gray-50">
    <PageHeader title="标签管理" @toggle-sidebar="$emit('toggle-sidebar')" />
    <main class="w-full max-w-7xl mx-auto px-4 sm:px-6 lg:px-8 py-6 flex-grow">
      <SectionHeader
        :tabs="[{ name: 'favourite', label: '喜爱的标签' }, { name: 'blocked', label: '厌恶的标签' }, { name: 'alias', label: '标签别名映射' }]"
        :active-tab="activeTab"
        @update:active-tab="activeTab = $event as 'favourite' | 'blocked' | 'alias'"
        :add-button-text="activeTab === 'favourite' ? '添加喜爱标签' : activeTab === 'blocked' ? '添加厌恶标签' : '添加别名映射'"
        :show-refresh="true"
        :loading="refreshing"
        @add="openModal()"
        @refresh="void fetchData()"
      >
        <template #actions v-if="activeTab === 'alias'">
          <button
            @click="openSuggestAll"
            class="flex items-center px-4 py-2 bg-indigo-600 text-white rounded-md hover:bg-indigo-700 transition-colors shadow-sm text-sm font-medium whitespace-nowrap cursor-pointer"
          >
            <Sparkles class="w-4 h-4 mr-2" /> 别名建议
          </button>
        </template>
      </SectionHeader>

      <ErrorAlert :message="activeError" :retryable="true" @retry="void fetchData()" />

      <!-- 厌恶标签的全局排除开关 -->
      <div
        v-if="activeTab === 'blocked'"
        class="mb-4 bg-white border border-gray-200 rounded-lg px-4 py-3 flex items-center justify-between gap-4"
      >
        <div class="min-w-0">
          <p class="text-sm font-medium text-gray-900">在浏览列表中排除厌恶标签小说</p>
          <p class="text-xs text-gray-500 mt-0.5">
            带厌恶标签的小说将从列表、搜索、计数与全选中隐藏（抓取入库不受影响）
          </p>
        </div>
        <AppSwitch
          :model-value="excludeBlocked"
          :disabled="isUpdatingConfig"
          aria-label="在浏览列表中排除厌恶标签小说"
          @update:model-value="toggleExclude"
        />
      </div>

      <!-- 搜索/筛选栏 -->
      <div class="mb-4 flex items-center gap-3">
        <div class="relative flex-1 max-w-md">
          <Search class="w-4 h-4 text-gray-400 absolute left-3 top-1/2 -translate-y-1/2 pointer-events-none" />
          <input
            v-model="searchQuery"
            type="text"
            :placeholder="activeTab === 'alias' ? '搜索聚合标签或原标签…' : '搜索标签名称…'"
            data-testid="tag-management-search"
            class="block w-full pl-9 pr-8 py-2 bg-white border border-gray-200 rounded-lg text-sm focus:outline-none focus:ring-2 focus:ring-blue-500 focus:border-blue-500"
          />
          <button
            v-if="searchQuery"
            type="button"
            aria-label="清空搜索"
            class="absolute right-2.5 top-1/2 -translate-y-1/2 text-gray-400 hover:text-gray-600 cursor-pointer"
            @click="searchQuery = ''"
          >
            <X class="w-4 h-4" />
          </button>
        </div>
        <span v-if="normalizedSearch" class="text-xs text-gray-500">
          匹配 {{ activeTab === 'alias' ? filteredAliasGroups.length : filteredTags.length }} 项
        </span>
      </div>

      <DraggableTable
        v-if="activeTab !== 'alias'"
        :items="filteredTags"
        :columns="tagColumns"
        :loading="loading"
        :disabled="Boolean(normalizedSearch)"
        item-key="id"
        :empty-text="normalizedSearch ? '没有匹配的标签' : '暂无标签'"
        @reorder="onDragEnd"
      >
        <template #tag="{ item: tag }">
          <div class="inline-flex items-center gap-2">
            <button
              type="button"
              data-testid="tag-name-link"
              class="text-sm font-medium text-gray-900 hover:text-blue-600 hover:underline cursor-pointer text-left"
              :title="`查看包含「${tag.tag}」的小说`"
              @click="goToTag(tag.tag)"
            >
              {{ tag.tag }}
            </button>
            <span
              v-if="typeof tag.reference_count === 'number'"
              data-testid="tag-ref-count"
              class="inline-flex items-center px-2 py-0.5 rounded-full text-xs font-medium bg-gray-100 text-gray-600 tabular-nums"
              :title="`共 ${tag.reference_count} 篇小说`"
            >
              {{ tag.reference_count }}
            </span>
          </div>
        </template>
        <template #actions="{ item: tag }">
          <div class="flex items-center justify-end space-x-4">
            <button
              type="button"
              data-testid="toggle-pref-btn"
              :disabled="switchingPrefId === tag.id"
              class="text-amber-600 hover:text-amber-800 text-sm font-medium cursor-pointer disabled:opacity-50"
              @click="switchPreference(tag)"
            >
              {{ tag.preference === 'favourite' ? '切换为厌恶' : '切换为喜爱' }}
            </button>
            <button
              v-if="!aliasedTagSet.has(tag.tag.toLowerCase())"
              type="button"
              data-testid="find-similar-btn"
              class="text-indigo-600 hover:text-indigo-900 text-sm font-medium cursor-pointer"
              @click="openSuggestForTag(tag.tag)"
            >
              找相似
            </button>
            <button
              type="button"
              @click="removeTag(tag)"
              class="text-red-600 hover:text-red-900 text-sm font-medium cursor-pointer"
            >
              删除
            </button>
          </div>
        </template>
      </DraggableTable>

      <DraggableTable
        v-else
        :items="filteredAliasGroups"
        :columns="aliasColumns"
        :loading="loading"
        item-key="target"
        :disabled="true"
        :empty-text="normalizedSearch ? '没有匹配的别名映射' : '暂无别名映射'"
      >
        <template #target="{ item: group }">
          <div class="inline-flex items-center gap-2">
            <button
              type="button"
              data-testid="alias-target-link"
              class="text-sm font-medium text-gray-900 hover:text-blue-600 hover:underline cursor-pointer text-left"
              :title="`查看包含「${group.target}」的小说`"
              @click="goToTag(group.target)"
            >
              {{ group.target }}
            </button>
            <span
              v-if="aliasTargetCountMap.has(group.target.toLowerCase())"
              data-testid="alias-target-count"
              class="inline-flex items-center px-2 py-0.5 rounded-full text-xs font-medium bg-gray-100 text-gray-600 tabular-nums"
            >
              {{ aliasTargetCountMap.get(group.target.toLowerCase()) }}
            </span>
          </div>
        </template>
        <template #sources="{ item: group }">
          <div
            class="truncate max-w-md text-sm text-gray-900"
            :title="group.sources.join(', ')"
          >
            {{ group.sources.join(', ') }}
          </div>
        </template>
        <template #actions="{ item: group }">
          <div class="flex items-center justify-end space-x-4">
            <button
              type="button"
              @click="openEditModal(group)"
              class="text-indigo-600 hover:text-indigo-900 text-sm font-medium cursor-pointer"
            >
              编辑
            </button>
            <button
              type="button"
              @click="removeAliasGroup(group)"
              class="text-red-600 hover:text-red-900 text-sm font-medium cursor-pointer"
            >
              删除
            </button>
          </div>
        </template>
      </DraggableTable>
    </main>

    <BaseModal
      :is-open="showModal"
      :title="activeTab === 'favourite' ? '添加喜爱标签' : activeTab === 'blocked' ? '添加厌恶标签' : (isEditingAlias ? '编辑别名映射' : '添加别名映射')"
      :loading="saving"
      @close="closeModal"
      @confirm="saveTag"
    >
      <template v-if="activeTab !== 'alias'">
        <FormField label="标签名称">
          <template #default="{ id }">
            <div class="relative mt-1">
              <input
                :id="id"
                :value="currentTag"
                type="text"
                required
                autocomplete="off"
                placeholder="输入标签名称搜索或新建…"
                data-testid="pref-tag-input"
                class="focus:ring-blue-500 focus:border-blue-500 block w-full shadow-sm sm:text-sm border-gray-300 rounded-md p-2 border"
                @focus="scheduleSingleAutocomplete('pref', currentTag)"
                @blur="closeSingleAutocomplete()"
                @input="
                  (e) => {
                    currentTag = (e.target as HTMLInputElement).value
                    scheduleSingleAutocomplete('pref', currentTag)
                  }
                "
                @keydown="onSingleInputKeydown('pref', $event)"
              />
              <ul
                v-if="singleAutoField === 'pref' && singleSuggestions.length > 0"
                role="listbox"
                data-testid="pref-tag-autocomplete"
                class="absolute z-30 mt-1 w-full bg-white border border-gray-200 rounded-md shadow-lg max-h-52 overflow-y-auto py-1 text-xs"
              >
                <li
                  v-for="(item, idx) in singleSuggestions"
                  :key="item.name"
                  role="option"
                  :aria-selected="idx === singleActiveIndex"
                  class="px-3 py-1.5 flex items-center justify-between gap-2 cursor-pointer"
                  :class="idx === singleActiveIndex ? 'bg-blue-50 text-blue-900' : 'hover:bg-gray-50 text-gray-900'"
                  @mousedown.prevent="selectSingleSuggestion('pref', item)"
                  @mouseenter="singleActiveIndex = idx"
                >
                  <span class="truncate font-medium">{{ item.name }}</span>
                  <span class="shrink-0 inline-flex items-center gap-1.5">
                    <span
                      v-if="item.preference === 'favourite'"
                      class="px-1.5 py-0.5 rounded text-[11px] bg-blue-50 text-blue-700 border border-blue-200"
                    >
                      喜爱
                    </span>
                    <span
                      v-else-if="item.preference === 'blocked'"
                      class="px-1.5 py-0.5 rounded text-[11px] bg-red-50 text-red-700 border border-red-200"
                    >
                      厌恶
                    </span>
                    <span class="text-gray-400 tabular-nums">{{ item.reference_count }}</span>
                  </span>
                </li>
              </ul>
            </div>
          </template>
        </FormField>
      </template>
      <template v-else>
        <div class="space-y-4">
          <FormField label="聚合标签(目标)">
            <template #default="{ id }">
              <div class="relative mt-1">
                <input
                  :id="id"
                  :value="aliasTarget"
                  type="text"
                  required
                  autocomplete="off"
                  placeholder="例如: NTR"
                  data-testid="alias-target-input"
                  class="focus:ring-blue-500 focus:border-blue-500 block w-full shadow-sm sm:text-sm border-gray-300 rounded-md p-2 border"
                  @focus="scheduleSingleAutocomplete('aliasTarget', aliasTarget)"
                  @blur="closeSingleAutocomplete()"
                  @input="
                    (e) => {
                      aliasTarget = (e.target as HTMLInputElement).value
                      scheduleSingleAutocomplete('aliasTarget', aliasTarget)
                    }
                  "
                  @keydown="onSingleInputKeydown('aliasTarget', $event)"
                />
                <ul
                  v-if="singleAutoField === 'aliasTarget' && singleSuggestions.length > 0"
                  role="listbox"
                  data-testid="alias-target-autocomplete"
                  class="absolute z-30 mt-1 w-full bg-white border border-gray-200 rounded-md shadow-lg max-h-52 overflow-y-auto py-1 text-xs"
                >
                  <li
                    v-for="(item, idx) in singleSuggestions"
                    :key="item.name"
                    role="option"
                    :aria-selected="idx === singleActiveIndex"
                    class="px-3 py-1.5 flex items-center justify-between gap-2 cursor-pointer"
                    :class="idx === singleActiveIndex ? 'bg-blue-50 text-blue-900' : 'hover:bg-gray-50 text-gray-900'"
                    @mousedown.prevent="selectSingleSuggestion('aliasTarget', item)"
                    @mouseenter="singleActiveIndex = idx"
                  >
                    <span class="truncate font-medium">{{ item.name }}</span>
                    <span class="shrink-0 text-gray-400 tabular-nums">{{ item.reference_count }}</span>
                  </li>
                </ul>
              </div>
              <p
                v-if="isEditingAlias"
                data-testid="alias-rename-helper"
                class="mt-1.5 text-xs text-gray-500"
              >
                重命名后原聚合标签也会自动加入别名映射，防止下次同步回流
              </p>
            </template>
          </FormField>

          <TagChipInput
            ref="aliasSourcesInputRef"
            v-model="aliasSources"
            label="被聚合标签(原标签)"
            mode="chips"
            placeholder="例如: ntr, 绿帽 (回车添加，逗号分隔多个)"
            input-test-id="alias-sources-input"
            tags-test-id="alias-sources-tags"
            tag-remove-test-id-prefix="alias-source-remove-"
          />
        </div>
      </template>
    </BaseModal>

    <AliasSuggestModal
      :is-open="showSuggestModal"
      :target-tag="suggestTargetTag"
      @close="closeSuggestModal"
      @updated="invalidateAfterTagChange({ prefs: true, aliases: true, novels: true })"
    />
  </div>
</template>
