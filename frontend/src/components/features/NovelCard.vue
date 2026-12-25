<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref } from 'vue'
import { useSources } from '../../composables/useSources'
import { DEFAULT_LIKE_TIERS, hexToRgba, matchLikeTier } from '../../lib/filterTiers'
import { formatLocalDate, formatNumber } from '../../lib/utils'
import { cardToSelectionKey, selectionKeyString, type LikeFilterTier, type Novel, type TagPreference } from '../../types'

export interface NovelStateChange {
  id: number
  field: 'is_favourite' | 'is_special_follow'
  value: boolean
  seriesId?: number | null
}

const props = defineProps<{
  novel: Novel
  isActive: boolean
  tagPreferenceMap?: ReadonlyMap<string, TagPreference['preference']>
  tagPreferences?: readonly TagPreference[]
  likeTiers?: readonly LikeFilterTier[]
  defaultExportFormat?: 'txt' | 'prefer_epub'
  batchMode?: boolean
  batchSelected?: boolean
}>()

const emit = defineEmits<{
  search: [type: 'author' | 'series' | 'tag', value: string | number]
  'exclude-tag': [tag: string]
  'set-tag-preference': [payload: { tag: string; preference: 'favourite' | 'blocked' | null }]
  'find-similar-tag': [tag: string]
  'toggle-active': [key: string]
  'toggle-batch-select': [novel: Novel]
  'toggle-favourite': [novel: Novel]
  'toggle-follow': [novel: Novel]
  download: [novel: Novel]
  edit: [novel: Novel]
}>()

const { getBadge } = useSources()

const showMobileActions = computed(() => props.isActive)
const isSeriesCard = computed(() => Boolean(props.novel.is_series && props.novel.series_id != null))
const isBodyLocked = computed(() => Boolean(props.novel.body_locked))
const hasEpubReady = computed(() => Boolean(props.novel.has_epub))
const isMissingSource = computed(() => Boolean(props.novel.file_missing))
const downloadLabel = computed(() => {
  if (!props.defaultExportFormat) return '下载'
  return props.defaultExportFormat === 'prefer_epub' && hasEpubReady.value ? '下载 EPUB' : '下载 TXT'
})
const sourceBadge = computed(() => getBadge(props.novel.source))

const badges = computed(() => {
  const list: { key: string; label: string; class: string; title: string }[] = []
  if (sourceBadge.value) {
    list.push({
      key: props.novel.source,
      label: sourceBadge.value.label,
      class: sourceBadge.value.class,
      title: sourceBadge.value.title,
    })
  }
  if (isSeriesCard.value) {
    list.push({
      key: 'series',
      label: '系列',
      class: 'bg-amber-100 text-amber-800',
      title: '系列作品',
    })
  }
  if (isBodyLocked.value) {
    list.push({
      key: 'fulltext',
      label: '全文',
      class: 'bg-sky-100 text-sky-800',
      title: '正文已替换为本地全本（已锁定，同步不覆盖）',
    })
  }
  if (hasEpubReady.value) {
    list.push({
      key: 'epub',
      label: 'EPUB',
      class: 'bg-green-100 text-green-800',
      title: '已生成 EPUB',
    })
  }
  if (isMissingSource.value) {
    list.push({
      key: 'missing',
      label: '缺文件',
      class: 'bg-red-100 text-red-800',
      title: '本地正文文件已丢失，需重新下载',
    })
  }
  return list
})

const handleCardClick = (e: Event) => {
  e.stopPropagation()
  if (props.batchMode) {
    emit('toggle-batch-select', props.novel)
    return
  }
  emit('toggle-active', selectionKeyString(cardToSelectionKey(props.novel)))
}

const stopPropagation = (e: Event) => {
  e.stopPropagation()
}

const handleTitleClick = (e: Event) => {
  if (props.batchMode) {
    e.preventDefault()
    e.stopPropagation()
    emit('toggle-batch-select', props.novel)
    return
  }
  stopPropagation(e)
}

const handleSeriesClick = (e: Event) => {
  if (!props.novel.series_id) return
  e.stopPropagation()
  emit('search', 'series', props.novel.series_id)
}

const handleAuthorClick = (e: Event) => {
  if (!props.novel.author_id) return
  e.stopPropagation()
  emit('search', 'author', props.novel.author_id)
}

const matchedLikeTier = computed(() =>
  matchLikeTier(props.novel.like || 0, props.likeTiers ?? DEFAULT_LIKE_TIERS),
)

const likeBorderClass = computed(() => {
  if (props.batchMode && props.batchSelected) {
    return 'ring-2 ring-blue-400 border-transparent shadow-[0_0_15px_rgba(59,130,246,0.25)]'
  }
  if (matchedLikeTier.value) {
    return 'ring-2 ring-[var(--like-ring-color)] border-transparent shadow-[0_0_15px_var(--like-glow-color)]'
  }
  return 'border-gray-100'
})

const likeBorderStyle = computed<Record<string, string> | undefined>(() => {
  if (props.batchMode && props.batchSelected) return undefined
  if (!matchedLikeTier.value) return undefined
  return {
    '--like-ring-color': matchedLikeTier.value.color,
    '--like-glow-color': hexToRgba(matchedLikeTier.value.color, 0.45),
  }
})

interface TagPrefEntry {
  preference: TagPreference['preference']
  sortIndex: number
}

const tagPrefLookup = computed(() => {
  const exact = new Map<string, TagPrefEntry>()
  const lower = new Map<string, TagPrefEntry>()
  for (const p of props.tagPreferences ?? []) {
    const entry: TagPrefEntry = { preference: p.preference, sortIndex: p.sort_index }
    if (!exact.has(p.tag)) exact.set(p.tag, entry)
    const key = p.tag.toLowerCase()
    if (!lower.has(key)) lower.set(key, entry)
  }
  if (props.tagPreferenceMap && props.tagPreferenceMap.size > 0) {
    for (const [k, v] of props.tagPreferenceMap.entries()) {
      const entry: TagPrefEntry = { preference: v, sortIndex: Number.MAX_SAFE_INTEGER }
      if (!exact.has(k)) exact.set(k, entry)
      const key = k.toLowerCase()
      if (!lower.has(key)) lower.set(key, entry)
    }
  }
  return { exact, lower }
})

const getTagPrefEntry = (tag: string): TagPrefEntry | undefined =>
  tagPrefLookup.value.exact.get(tag) ?? tagPrefLookup.value.lower.get(tag.toLowerCase())

const sortedTags = computed<string[]>(() => {
  const raw = props.novel.tags || []
  if (raw.length <= 1) return raw
  return raw
    .map((tag, index) => {
      const entry = getTagPrefEntry(tag)
      const bucket =
        entry?.preference === 'favourite' ? 0 : entry?.preference === 'blocked' ? 2 : 1
      return {
        tag,
        index,
        bucket,
        sortIndex: entry?.sortIndex ?? Number.MAX_SAFE_INTEGER,
      }
    })
    .sort((a, b) => {
      if (a.bucket !== b.bucket) return a.bucket - b.bucket
      if (a.bucket === 0 && a.sortIndex !== b.sortIndex) return a.sortIndex - b.sortIndex
      return a.index - b.index
    })
    .map((item) => item.tag)
})

const getTagClass = (tag: string) => {
  const preference = getTagPrefEntry(tag)?.preference
  if (preference === 'favourite') return 'bg-blue-100 text-blue-800 font-bold'
  if (preference === 'blocked') return 'line-through text-red-400 bg-gray-50'
  return 'bg-gray-100 text-gray-800'
}

// ---- Tag quick-action floating context menu ----
const MENU_ESTIMATED_WIDTH = 176
const MENU_ESTIMATED_HEIGHT = 216
const MENU_MARGIN = 8

const tagMenu = ref<{ tag: string; x: number; y: number } | null>(null)
const tagMenuRef = ref<HTMLElement | null>(null)

const tagMenuPreference = computed<TagPreference['preference'] | undefined>(() =>
  tagMenu.value ? getTagPrefEntry(tagMenu.value.tag)?.preference : undefined,
)

function clampMenuPosition(rawX: number, rawY: number, width: number, height: number) {
  const vw = typeof window !== 'undefined' ? window.innerWidth : 1024
  const vh = typeof window !== 'undefined' ? window.innerHeight : 768
  return {
    x: Math.max(MENU_MARGIN, Math.min(rawX, vw - width - MENU_MARGIN)),
    y: Math.max(MENU_MARGIN, Math.min(rawY, vh - height - MENU_MARGIN)),
  }
}

function detachMenuListeners() {
  document.removeEventListener('mousedown', handleOutsidePointer, true)
  document.removeEventListener('contextmenu', handleOutsideContextMenu, true)
  document.removeEventListener('keydown', handleMenuKeydown, true)
  window.removeEventListener('scroll', closeTagMenu, true)
  window.removeEventListener('resize', closeTagMenu)
}

function closeTagMenu() {
  if (!tagMenu.value) return
  tagMenu.value = null
  detachMenuListeners()
}

function handleOutsidePointer(event: MouseEvent) {
  if (tagMenuRef.value && tagMenuRef.value.contains(event.target as Node)) return
  closeTagMenu()
}

function handleOutsideContextMenu(event: MouseEvent) {
  if (tagMenuRef.value && tagMenuRef.value.contains(event.target as Node)) return
  closeTagMenu()
}

function handleMenuKeydown(event: KeyboardEvent) {
  if (event.key === 'Escape') {
    event.preventDefault()
    closeTagMenu()
  }
}

function attachMenuListeners() {
  detachMenuListeners()
  document.addEventListener('mousedown', handleOutsidePointer, true)
  document.addEventListener('contextmenu', handleOutsideContextMenu, true)
  document.addEventListener('keydown', handleMenuKeydown, true)
  window.addEventListener('scroll', closeTagMenu, true)
  window.addEventListener('resize', closeTagMenu)
}

async function showTagMenuAt(tag: string, rawX: number, rawY: number) {
  const initial = clampMenuPosition(rawX, rawY, MENU_ESTIMATED_WIDTH, MENU_ESTIMATED_HEIGHT)
  tagMenu.value = { tag, x: initial.x, y: initial.y }
  attachMenuListeners()
  await nextTick()
  const rect = tagMenuRef.value?.getBoundingClientRect()
  if (rect && rect.width > 0 && rect.height > 0 && tagMenu.value) {
    const refined = clampMenuPosition(rawX, rawY, rect.width, rect.height)
    tagMenu.value = { ...tagMenu.value, x: refined.x, y: refined.y }
  }
}

function openTagMenu(event: MouseEvent, tag: string) {
  const rawX = event.clientX || (event.currentTarget as HTMLElement | null)?.getBoundingClientRect().left || 0
  const rawY = event.clientY || (event.currentTarget as HTMLElement | null)?.getBoundingClientRect().bottom || 0
  void showTagMenuAt(tag, rawX, rawY)
}

function openTagMenuFromElement(el: HTMLElement | null, tag: string) {
  const rect = el?.getBoundingClientRect()
  void showTagMenuAt(tag, rect ? rect.left : 16, rect ? rect.bottom + 4 : 16)
}

function handleTagClick(event: MouseEvent, tag: string) {
  event.stopPropagation()
  if (event.shiftKey) {
    openTagMenu(event, tag)
    return
  }
  closeTagMenu()
  emit('search', 'tag', tag)
}

function runMenuFilter() {
  if (!tagMenu.value) return
  const tag = tagMenu.value.tag
  closeTagMenu()
  emit('search', 'tag', tag)
}

function runMenuExclude() {
  if (!tagMenu.value) return
  const tag = tagMenu.value.tag
  closeTagMenu()
  emit('exclude-tag', tag)
}

function runMenuToggleFavourite() {
  if (!tagMenu.value) return
  const tag = tagMenu.value.tag
  const nextPref = tagMenuPreference.value === 'favourite' ? null : 'favourite'
  closeTagMenu()
  emit('set-tag-preference', { tag, preference: nextPref })
}

function runMenuToggleBlocked() {
  if (!tagMenu.value) return
  const tag = tagMenu.value.tag
  const nextPref = tagMenuPreference.value === 'blocked' ? null : 'blocked'
  closeTagMenu()
  emit('set-tag-preference', { tag, preference: nextPref })
}

function runMenuFindSimilar() {
  if (!tagMenu.value) return
  const tag = tagMenu.value.tag
  closeTagMenu()
  emit('find-similar-tag', tag)
}

onBeforeUnmount(() => {
  detachMenuListeners()
})
</script>

<template>
  <div
    class="relative group bg-white rounded-xl shadow-sm hover:shadow-xl duration-300 transition-[box-shadow,border-color] overflow-hidden flex flex-col border cursor-pointer"
    :class="likeBorderClass"
    :style="likeBorderStyle"
    @click="handleCardClick"
  >
    <button
      type="button"
      class="sr-only focus:not-sr-only focus:absolute focus:top-2 focus:left-2 focus:z-10 focus:px-3 focus:py-1.5 focus:rounded-md focus:bg-white focus:border focus:border-gray-300 focus:text-sm"
      :aria-expanded="isActive"
      @click="handleCardClick"
    >
      {{ batchMode ? (batchSelected ? '取消勾选' : '勾选') : (isActive ? '收起操作' : '展开操作') }}
    </button>
    <div class="p-5 grow flex flex-col">
      <div class="mb-1">
        <a
          v-if="novel.external_url"
          :href="novel.external_url"
          target="_blank"
          rel="noopener noreferrer"
          class="text-lg font-bold text-gray-900 hover:text-blue-600 inline-block"
          :title="novel.title"
          @click="handleTitleClick"
        >
          {{ novel.title }}
        </a>
        <span
          v-else
          class="text-lg font-bold text-gray-900 inline-block"
          :title="novel.title"
          @click="handleTitleClick"
        >
          {{ novel.title }}
        </span>
      </div>
      <div v-if="novel.series_name || novel.series_id" class="text-sm text-gray-500 mb-1 flex items-start">
        <span class="shrink-0 whitespace-nowrap">系列：</span>
        <span
          :class="[{ 'cursor-pointer hover:text-blue-600': novel.series_id }, 'wrap-break-word']"
          @click="handleSeriesClick"
        >
          <template v-if="isSeriesCard">
            {{ novel.series_name || novel.title || `系列 #${novel.series_id}` }}
          </template>
          <template v-else>
            {{ novel.series_name || `系列 #${novel.series_id}` }}<template v-if="novel.series_index"> #{{ novel.series_index }}</template>
          </template>
        </span>
      </div>
      <div class="text-sm text-gray-500 mb-3 flex items-start">
        <span class="shrink-0 whitespace-nowrap">作者：</span>
        <span
          :class="[{ 'cursor-pointer hover:text-blue-600': novel.author_id }, 'wrap-break-word']"
          @click="handleAuthorClick"
        >
          {{ novel.author_name || '未知' }}
        </span>
      </div>

      <div class="flex flex-wrap gap-1">
        <span
          v-for="(tag, idx) in sortedTags"
          :key="`${tag}-${idx}`"
          data-testid="novel-card-tag"
          role="button"
          tabindex="0"
          title="左键筛选此标签；右键或 Shift+点击打开更多操作"
          class="inline-flex items-center px-2 py-0.5 rounded text-xs font-medium cursor-pointer hover:bg-gray-200 hover:text-blue-600 transition-colors"
          :class="getTagClass(tag)"
          @click="handleTagClick($event, tag)"
          @contextmenu.prevent.stop="openTagMenu($event, tag)"
          @keydown.enter.prevent.stop="emit('search', 'tag', tag)"
          @keydown.f10.shift.prevent.stop="openTagMenuFromElement($event.currentTarget as HTMLElement, tag)"
          @keydown.context-menu.prevent.stop="openTagMenuFromElement($event.currentTarget as HTMLElement, tag)"
        >
          {{ tag }}
        </span>
      </div>
    </div>

    <div class="px-5 py-4 bg-gray-50 border-t border-gray-100 flex flex-col gap-3 relative overflow-hidden">
      <div
        class="flex justify-between items-center text-xs text-gray-500 transition-opacity duration-300"
        :class="[batchMode ? 'opacity-100' : (showMobileActions ? 'opacity-0' : 'opacity-100 group-hover:opacity-0')]"
      >
        <div class="flex items-center gap-3">
          <span class="flex items-center gap-1" title="喜爱">❤️ {{ formatNumber(novel.like) }}</span>
          <span class="flex items-center gap-1" title="字数">📝 {{ formatNumber(novel.text) }}</span>
          <span class="flex items-center gap-1" title="日期">
            📅 {{ formatLocalDate(novel.create_time) || '—' }}
          </span>
        </div>
        <div v-if="badges.length" class="flex items-center gap-1 shrink-0" data-testid="novel-badges">
          <span
            v-for="badge in badges"
            :key="badge.key"
            class="inline-flex items-center px-1.5 py-0.5 rounded text-[10px] font-bold"
            :class="badge.class"
            :title="badge.title"
            :data-testid="`badge-${badge.key}`"
          >
            {{ badge.label }}
          </span>
        </div>
      </div>

      <div
        v-if="!batchMode"
        class="absolute inset-0 bg-white/95 border-t border-gray-100 flex items-center px-3 py-2 gap-2 transition-transform duration-300"
        :class="[
          'translate-y-full',
          'group-hover:translate-y-0',
          showMobileActions ? 'translate-y-0!' : '',
          showMobileActions ? 'backdrop-blur-sm' : 'group-hover:backdrop-blur-sm',
        ]"
        @click="stopPropagation"
      >
        <div class="flex-1 flex gap-2 h-full">
          <button
            class="flex-1 flex items-center justify-center text-xs font-medium text-gray-700 bg-gray-100 hover:bg-gray-200 rounded-lg transition-colors cursor-pointer"
            data-testid="novel-download"
            @click="stopPropagation($event); emit('download', novel)"
          >
            {{ downloadLabel }}
          </button>
          <button
            class="flex-1 flex items-center justify-center text-xs font-medium rounded-lg transition-colors cursor-pointer"
            :class="novel.is_favourite ? 'text-white bg-red-500 hover:bg-red-600' : 'text-gray-700 bg-gray-100 hover:bg-gray-200'"
            data-testid="novel-favourite"
            @click="stopPropagation($event); emit('toggle-favourite', novel)"
          >
            {{ novel.is_favourite ? '已收藏' : '收藏' }}
          </button>
          <button
            v-if="novel.author_id != null"
            class="flex-1 flex items-center justify-center text-xs font-medium rounded-lg transition-colors cursor-pointer"
            :class="novel.is_special_follow ? 'text-white bg-purple-500 hover:bg-purple-600' : 'text-gray-700 bg-gray-100 hover:bg-gray-200'"
            data-testid="novel-follow"
            @click="stopPropagation($event); emit('toggle-follow', novel)"
          >
            {{ novel.is_special_follow ? '已追更' : '追更' }}
          </button>
          <button
            class="flex-1 flex items-center justify-center text-xs font-medium text-gray-700 bg-gray-100 hover:bg-gray-200 rounded-lg transition-colors cursor-pointer"
            data-testid="novel-edit"
            @click="stopPropagation($event); emit('edit', novel)"
          >
            编辑
          </button>
        </div>
      </div>
    </div>

    <Teleport to="body">
      <div
        v-if="tagMenu"
        ref="tagMenuRef"
        role="menu"
        data-testid="tag-context-menu"
        :style="{ left: `${tagMenu.x}px`, top: `${tagMenu.y}px` }"
        class="fixed z-50 min-w-[172px] max-w-[240px] rounded-lg border border-gray-200 bg-white py-1 shadow-lg text-xs text-gray-700 select-none"
        @click.stop
        @contextmenu.prevent.stop
      >
        <div
          class="px-3 py-1 text-[11px] font-medium text-gray-400 border-b border-gray-100 truncate"
          :title="tagMenu.tag"
        >
          #{{ tagMenu.tag }}
        </div>
        <button
          type="button"
          role="menuitem"
          data-testid="tag-menu-filter"
          class="w-full text-left px-3 py-1.5 hover:bg-gray-100 text-gray-700 cursor-pointer transition-colors"
          @click="runMenuFilter"
        >
          筛选此标签
        </button>
        <button
          type="button"
          role="menuitem"
          data-testid="tag-menu-exclude"
          class="w-full text-left px-3 py-1.5 hover:bg-rose-50 text-rose-600 cursor-pointer transition-colors"
          @click="runMenuExclude"
        >
          临时排除此标签
        </button>
        <div class="my-1 border-t border-gray-100"></div>
        <button
          type="button"
          role="menuitem"
          data-testid="tag-menu-toggle-favourite"
          class="w-full text-left px-3 py-1.5 hover:bg-blue-50 text-blue-700 cursor-pointer transition-colors"
          @click="runMenuToggleFavourite"
        >
          {{ tagMenuPreference === 'favourite' ? '取消喜爱标签' : '设为喜爱标签' }}
        </button>
        <button
          type="button"
          role="menuitem"
          data-testid="tag-menu-toggle-blocked"
          class="w-full text-left px-3 py-1.5 hover:bg-red-50 text-red-600 cursor-pointer transition-colors"
          @click="runMenuToggleBlocked"
        >
          {{ tagMenuPreference === 'blocked' ? '取消厌恶标签' : '设为厌恶标签' }}
        </button>
        <div class="my-1 border-t border-gray-100"></div>
        <button
          type="button"
          role="menuitem"
          data-testid="tag-menu-find-similar"
          class="w-full text-left px-3 py-1.5 hover:bg-gray-100 text-gray-700 cursor-pointer transition-colors"
          @click="runMenuFindSimilar"
        >
          查找相似别名
        </button>
      </div>
    </Teleport>
  </div>
</template>
