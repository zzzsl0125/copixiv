<script setup lang="ts">
import { X, History } from '@lucide/vue'
import type { SearchHistory } from '../../types'

defineProps<{
  history: SearchHistory[]
  show: boolean
}>()

const emit = defineEmits<{
  (e: 'select-item', item: SearchHistory): void
  (e: 'delete-item', id: number): void
  (e: 'clear-all'): void
}>()

const SEARCH_TYPE_LABELS: Record<string, string> = {
  author: '作者',
  author_name: '作者',
  author_id: '作者 ID',
  series: '系列',
  series_name: '系列',
  series_id: '系列 ID',
  tag: '标签',
  tags: '标签',
  title: '标题',
  id: 'ID',
  source: '书源',
  is_favourite: '收藏',
  is_special_follow: '特别关注',
  has_epub: 'EPUB',
  like: '点赞',
  view: '浏览',
  text: '字数',
  create_time: '日期',
  series_index: '章节号',
}

function formatSearchTypeLabel(type: string): string {
  return SEARCH_TYPE_LABELS[type] ?? type
}
</script>

<template>
  <div v-if="show && history.length > 0" class="absolute top-full mt-2 w-full max-w-md bg-white border border-gray-200 rounded-md shadow-lg z-20">
    <div class="px-4 py-2 flex justify-between items-center border-b border-gray-200">
      <h3 class="text-sm font-semibold text-gray-700">搜索历史</h3>
      <button type="button" @click.stop="emit('clear-all')" class="text-xs text-blue-500 hover:text-blue-700">
        全部清除
      </button>
    </div>
    <ul class="py-1 max-h-60 overflow-y-auto">
      <li
        v-for="item in history"
        :key="item.id"
        role="button"
        tabindex="0"
        @click="emit('select-item', item)"
        @keydown.enter.prevent="emit('select-item', item)"
        @keydown.space.prevent="emit('select-item', item)"
        class="px-4 py-2 text-sm text-gray-800 hover:bg-gray-100 cursor-pointer flex justify-between items-center gap-2 group focus:bg-gray-100 focus:outline-none"
      >
        <div class="flex items-center min-w-0">
          <History class="w-4 h-4 mr-2 text-gray-400 shrink-0" aria-hidden="true" />
          <span class="truncate">{{ item.display_value || item.value }}</span>
          <span
            v-if="item.type !== 'keyword'"
            class="ml-2 shrink-0 text-xs text-gray-500 bg-gray-200 px-1.5 py-0.5 rounded"
          >
            {{ formatSearchTypeLabel(item.type) }}
          </span>
        </div>
        <button
          type="button"
          @click.stop="emit('delete-item', item.id)"
          class="shrink-0 text-gray-400 hover:text-gray-600 opacity-100 sm:opacity-0 sm:group-hover:opacity-100 focus:opacity-100 transition-opacity"
          :aria-label="`删除搜索历史：${item.display_value || item.value}`"
        >
          <X class="w-4 h-4" />
        </button>
      </li>
    </ul>
  </div>
</template>
