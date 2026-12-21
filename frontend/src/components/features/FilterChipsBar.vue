<script setup lang="ts">
import { computed } from 'vue'
import { X } from '@lucide/vue'
import type { FilterChipField } from '../../composables'
import type { NovelFilters } from '../../types'

const props = defineProps<{
  filters: NovelFilters
}>()

const emit = defineEmits<{
  remove: [field: FilterChipField, value?: string]
  'clear-all': []
}>()

interface ChipItem {
  key: string
  field: FilterChipField
  value?: string
  label: string
}

const VIEW_LABELS: Record<string, string> = {
  favourites: '我的收藏',
  special_follow: '特别关注',
}

const chips = computed<ChipItem[]>(() => {
  const f = props.filters
  const out: ChipItem[] = []
  if (f.view && f.view !== 'all') {
    out.push({ key: `view:${f.view}`, field: 'view', label: `视图：${VIEW_LABELS[f.view] ?? f.view}` })
  }
  if (f.source) {
    out.push({ key: `source:${f.source}`, field: 'source', label: `书源：${f.source}` })
  }
  if (f.series_id != null) {
    out.push({ key: `series:${f.series_id}`, field: 'series_id', label: `系列 #${f.series_id}` })
  }
  if (f.author_id != null) {
    out.push({ key: `author:${f.author_id}`, field: 'author_id', label: `作者 #${f.author_id}` })
  }
  for (const tag of f.tags) {
    out.push({ key: `tag:${tag}`, field: 'tag', value: tag, label: `标签：${tag}` })
  }
  if (f.source_key) {
    out.push({ key: `source_key:${f.source_key}`, field: 'source_key', label: `外部键：${f.source_key}` })
  }
  if (f.has_epub !== undefined) {
    out.push({
      key: `has_epub:${f.has_epub}`,
      field: 'has_epub',
      label: f.has_epub ? '仅含 EPUB' : '不含 EPUB',
    })
  }
  if (f.q.trim()) {
    out.push({ key: `q:${f.q.trim()}`, field: 'q', label: `搜索：${f.q.trim()}` })
  }
  return out
})
</script>

<template>
  <div
    v-if="chips.length > 0"
    data-testid="filter-chips-bar"
    class="w-full bg-gray-50/90 border-b border-gray-200 backdrop-blur-sm"
  >
    <div class="max-w-7xl mx-auto px-4 sm:px-6 lg:px-8 py-2 flex flex-wrap items-center gap-1.5">
      <span
        v-for="chip in chips"
        :key="chip.key"
        :data-testid="`filter-chip-${chip.field}`"
        class="inline-flex items-center gap-1 px-2.5 py-0.5 rounded-full text-xs font-medium bg-blue-50 text-blue-700 border border-blue-200"
      >
        <span class="max-w-xs truncate">{{ chip.label }}</span>
        <button
          type="button"
          class="p-0.5 rounded-full hover:bg-blue-200/70 text-blue-600 cursor-pointer"
          :aria-label="`移除筛选：${chip.label}`"
          @click="emit('remove', chip.field, chip.value)"
        >
          <X class="w-3 h-3" />
        </button>
      </span>
      <button
        v-if="chips.length > 1"
        type="button"
        data-testid="filter-chips-clear-all"
        class="ml-1 text-xs text-gray-500 hover:text-gray-800 hover:underline cursor-pointer"
        @click="emit('clear-all')"
      >
        清除全部
      </button>
    </div>
  </div>
</template>
