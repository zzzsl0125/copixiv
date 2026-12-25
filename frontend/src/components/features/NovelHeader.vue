<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useQuery, useQueryClient } from '@tanstack/vue-query'
import { Search, Menu, X, Tags } from '@lucide/vue'
import AppLogo from '../ui/AppLogo.vue'
import SearchHistoryPopup from './SearchHistoryPopup.vue'
import { getApiErrorMessage, queryKeys, searchHistoryApi } from '../../api'
import { useToast, type FilterChipField } from '../../composables'
import { hasNarrowingFilters } from '../../config'
import type { NovelFilters, SearchHistory } from '../../types'

const props = defineProps<{
  filters: NovelFilters
  authorLabel?: string | null
  seriesLabel?: string | null
  hasFavouriteTags?: boolean
}>()

const emit = defineEmits<{
  (e: 'search', q?: string): void
  (e: 'select-history', item: SearchHistory): void
  (e: 'remove-chip', field: FilterChipField, value?: string): void
  (e: 'toggle-only-favourite-tags'): void
  (e: 'clear-all'): void
  (e: 'toggle-sidebar'): void
  (e: 'logo-click'): void
}>()

interface ChipItem {
  key: string
  field: FilterChipField
  value?: string
  label: string
  variant?: 'default' | 'exclude' | 'favourite'
}

const VIEW_LABELS: Record<string, string> = {
  favourites: '我的收藏',
  special_follow: '特别关注',
}

const toast = useToast()
const queryClient = useQueryClient()
const localQuery = ref(props.filters.q)
const inputRef = ref<HTMLInputElement | null>(null)

watch(
  () => props.filters.q,
  (nextQ) => {
    localQuery.value = nextQ
  },
)

const inlineChips = computed<ChipItem[]>(() => {
  const f = props.filters
  const hasNarrowing = hasNarrowingFilters(f)
  const out: ChipItem[] = []
  if (hasNarrowing && f.view && f.view !== 'all') {
    out.push({
      key: `view:${f.view}`,
      field: 'view',
      label: VIEW_LABELS[f.view] ?? f.view,
    })
  }
  if (f.series_id != null) {
    out.push({
      key: `series:${f.series_id}`,
      field: 'series_id',
      label: `系列：${props.seriesLabel || `#${f.series_id}`}`,
    })
  }
  if (f.author_id != null) {
    out.push({
      key: `author:${f.author_id}`,
      field: 'author_id',
      label: `作者：${props.authorLabel || `#${f.author_id}`}`,
    })
  }
  if (f.only_favourite_tags) {
    out.push({
      key: 'only_favourite_tags',
      field: 'only_favourite_tags',
      label: '仅喜爱标签',
      variant: 'favourite',
    })
  }
  for (const tag of f.tags) {
    out.push({
      key: `tag:${tag}`,
      field: 'tag',
      value: tag,
      label: `标签：${tag}`,
    })
  }
  for (const tag of f.exclude_tags) {
    out.push({
      key: `exclude_tag:${tag}`,
      field: 'exclude_tag',
      value: tag,
      label: `排除：${tag}`,
      variant: 'exclude',
    })
  }
  if (f.source_key) {
    out.push({
      key: `source_key:${f.source_key}`,
      field: 'source_key',
      label: `外部键：${f.source_key}`,
    })
  }
  if (f.has_epub !== undefined) {
    out.push({
      key: `has_epub:${f.has_epub}`,
      field: 'has_epub',
      label: f.has_epub ? '仅含 EPUB' : '不含 EPUB',
    })
  }
  return out
})

const chipClass = (variant?: ChipItem['variant']) => {
  if (variant === 'exclude') return 'bg-rose-50 text-rose-700 border border-rose-200'
  if (variant === 'favourite') return 'bg-indigo-50 text-indigo-700 border border-indigo-200'
  return 'bg-blue-50 text-blue-700 border border-blue-200'
}

const chipRemoveBtnClass = (variant?: ChipItem['variant']) => {
  if (variant === 'exclude') return 'hover:bg-rose-200/70 text-rose-600'
  if (variant === 'favourite') return 'hover:bg-indigo-200/70 text-indigo-600'
  return 'hover:bg-blue-200/70 text-blue-600'
}

const hasClearable = computed(() => inlineChips.value.length > 0 || localQuery.value.trim().length > 0)

const placeholderText = computed(() => {
  if (inlineChips.value.length > 0) return '继续输入关键词筛选…'
  if (props.filters.view === 'favourites') return '在「我的收藏」中搜索标题 / 作者 / 标签…'
  if (props.filters.view === 'special_follow') return '在「特别关注」中搜索标题 / 作者 / 标签…'
  return '搜索标题 / 作者 / 系列 / 标签 / 作品链接或 ID…'
})

const focusInput = () => {
  inputRef.value?.focus()
}

const performSearch = () => {
  showHistory.value = false
  void queryClient.invalidateQueries({ queryKey: queryKeys.searchHistory() })
  emit('search', localQuery.value)
}

const handleBackspace = () => {
  if (localQuery.value !== '' || inlineChips.value.length === 0) return
  const last = inlineChips.value[inlineChips.value.length - 1]
  if (last) emit('remove-chip', last.field, last.value)
}

const handleClearSearch = () => {
  localQuery.value = ''
  showHistory.value = false
  emit('clear-all')
}

const showHistory = ref(false)
const searchContainer = ref<HTMLElement | null>(null)

const historyQuery = useQuery({
  queryKey: queryKeys.searchHistory(),
  queryFn: ({ signal }) => searchHistoryApi.getSearchHistory(signal),
  staleTime: 30_000,
  enabled: showHistory,
})

watch(
  () => historyQuery.error.value,
  (err) => {
    if (err) toast.error(getApiErrorMessage(err, '搜索历史加载失败'))
  },
)

const history = computed<SearchHistory[]>(() => historyQuery.data.value ?? [])

const handleFocus = () => {
  showHistory.value = true
}

const handleSelectItem = (item: SearchHistory) => {
  showHistory.value = false
  void queryClient.invalidateQueries({ queryKey: queryKeys.searchHistory() })
  emit('select-history', item)
}

const handleDeleteItem = async (id: number) => {
  try {
    await searchHistoryApi.deleteSearchHistoryItem(id)
    await queryClient.invalidateQueries({ queryKey: queryKeys.searchHistory() })
  } catch (err: unknown) {
    toast.error(getApiErrorMessage(err, '删除搜索历史失败'))
  }
}

const handleClearAllHistory = async () => {
  try {
    await searchHistoryApi.clearSearchHistory()
    queryClient.setQueryData(queryKeys.searchHistory(), [])
    showHistory.value = false
  } catch (err: unknown) {
    toast.error(getApiErrorMessage(err, '清空搜索历史失败'))
  }
}

const handleClickOutside = (event: MouseEvent) => {
  if (searchContainer.value && !searchContainer.value.contains(event.target as Node)) {
    showHistory.value = false
  }
}

onMounted(() => {
  document.addEventListener('mousedown', handleClickOutside)
})

onBeforeUnmount(() => {
  document.removeEventListener('mousedown', handleClickOutside)
})
</script>

<template>
  <header class="w-full bg-white shadow-sm">
    <h1 class="sr-only">小说列表</h1>
    <div class="max-w-7xl mx-auto px-4 sm:px-6 lg:px-8 py-4">
      <div class="flex flex-row gap-4 items-center justify-between">
        <div class="flex items-center gap-3">
          <button
            @click="$emit('toggle-sidebar')"
            class="md:hidden p-1 -ml-1 text-gray-500 hover:text-gray-700 focus:outline-none flex-shrink-0"
            aria-label="打开菜单"
          >
            <Menu class="h-6 w-6" aria-hidden="true" />
          </button>
          <AppLogo class="flex-shrink-0" @click="$emit('logo-click')" />
        </div>

        <div class="flex flex-row gap-2 sm:gap-3 items-center justify-end flex-grow min-w-0">
          <div ref="searchContainer" class="relative w-full max-w-2xl min-w-0">
            <div
              class="flex items-center gap-1.5 px-2.5 py-1.5 min-h-[38px] border border-gray-300 rounded-md bg-white focus-within:ring-1 focus-within:ring-blue-500 focus-within:border-blue-500 cursor-text"
              data-testid="unified-search-box"
              @click="focusInput"
            >
              <Search class="h-4.5 w-4.5 text-gray-400 shrink-0" aria-hidden="true" />
              <div class="flex-1 flex flex-wrap items-center gap-1.5 min-w-0">
                <span
                  v-for="chip in inlineChips"
                  :key="chip.key"
                  :data-testid="`search-chip-${chip.field}`"
                  class="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-xs font-medium max-w-full"
                  :class="chipClass(chip.variant)"
                >
                  <span class="max-w-[200px] truncate">{{ chip.label }}</span>
                  <button
                    type="button"
                    class="p-0.5 rounded-full cursor-pointer shrink-0"
                    :class="chipRemoveBtnClass(chip.variant)"
                    :aria-label="`移除筛选：${chip.label}`"
                    @click.stop="emit('remove-chip', chip.field, chip.value)"
                  >
                    <X class="w-3 h-3" />
                  </button>
                </span>
                <input
                  ref="inputRef"
                  v-model="localQuery"
                  type="text"
                  autocomplete="off"
                  aria-label="搜索小说"
                  :placeholder="placeholderText"
                  class="flex-1 min-w-[120px] bg-transparent border-0 p-0 text-sm text-gray-900 placeholder-gray-400 focus:outline-none focus:ring-0"
                  @keyup.enter="performSearch"
                  @keydown.backspace="handleBackspace"
                  @focus="handleFocus"
                />
              </div>
              <button
                v-if="hasClearable"
                type="button"
                data-testid="search-clear-all"
                aria-label="清除搜索与筛选"
                class="p-0.5 rounded-full text-gray-400 hover:text-gray-700 hover:bg-gray-100 cursor-pointer shrink-0"
                @click.stop="handleClearSearch"
              >
                <X class="w-4 h-4" />
              </button>
            </div>
            <SearchHistoryPopup
              :history="history"
              :show="showHistory"
              @select-item="handleSelectItem"
              @delete-item="handleDeleteItem"
              @clear-all="handleClearAllHistory"
            />
          </div>
          <button
            v-if="hasFavouriteTags || filters.only_favourite_tags"
            type="button"
            data-testid="filter-only-fav-tags"
            :aria-pressed="Boolean(filters.only_favourite_tags)"
            aria-label="仅看喜爱标签"
            title="仅显示包含至少一个喜爱标签的小说"
            class="inline-flex items-center gap-1.5 px-2.5 sm:px-3 py-1.5 min-h-[38px] rounded-md border text-xs sm:text-sm font-medium whitespace-nowrap shrink-0 cursor-pointer transition-colors"
            :class="
              filters.only_favourite_tags
                ? 'border-indigo-300 bg-indigo-50 text-indigo-700 hover:bg-indigo-100'
                : 'border-gray-300 bg-white text-gray-600 hover:bg-gray-50 hover:text-gray-900'
            "
            @click="emit('toggle-only-favourite-tags')"
          >
            <Tags class="w-4 h-4 shrink-0" aria-hidden="true" />
            <span class="hidden sm:inline">仅看喜爱</span>
          </button>
        </div>
      </div>
    </div>
  </header>
</template>
