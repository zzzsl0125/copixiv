<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import { useQuery, useQueryClient } from '@tanstack/vue-query'
import NovelCard, { type NovelStateChange } from '../components/features/NovelCard.vue'
import NovelHeader from '../components/features/NovelHeader.vue'
import LoadMore from '../components/features/LoadMore.vue'
import EmptyState from '../components/ui/EmptyState.vue'
import CardSkeleton from '../components/ui/CardSkeleton.vue'
import ErrorAlert from '../components/ui/ErrorAlert.vue'
import BatchBar from '../components/features/BatchBar.vue'
import SeriesBar from '../components/features/SeriesBar.vue'
import ExclusionBar from '../components/features/ExclusionBar.vue'
import SourceShelfBar from '../components/features/SourceShelfBar.vue'
import NovelModalsHost from '../components/features/NovelModalsHost.vue'
import AliasSuggestModal from '../components/features/AliasSuggestModal.vue'
import {
  canonicalFilterKey,
  useBatchMode,
  useNovelShellState,
  useNovels,
  useSources,
  useSystem,
  useToast,
  useVirtualMasonry,
} from '../composables'
import { hasActiveStructuredQuery, shouldBypassBlockedTags } from '../config'
import { getApiErrorMessage, novelApi, queryKeys, tagPreferenceApi } from '../api'
import { downloadUrl } from '../lib/utils'
import {
  cardToSelectionKey,
  selectionKeyString,
  type BatchMetadataResult,
  type BatchOperationResult,
  type Novel,
  type SearchHistory,
  type SourceFetchResponse,
  type TagPreference,
} from '../types'
import type { NovelDeletedPayload } from '../components/features/EditNovelModal.vue'

const emit = defineEmits<{
  (e: 'toggle-sidebar'): void
}>()

const toast = useToast()
const queryClient = useQueryClient()
const viewingExcluded = ref(false)

const {
  novels,
  loading,
  error,
  noMoreData,
  filters,
  hasExcluded,
  isSeriesDrilldown,
  handleSearch,
  handleHistorySelect,
  removeFilterChip,
  handleLoadMore: loadMoreNovels,
  handleCardSearch,
  toggleOnlyFavouriteTags,
  resetFilters,
  invalidateNovels,
  patchNovelInCache,
  patchNovelStateInCache,
  removeNovelFromCache,
} = useNovels({ onlyBlocked: viewingExcluded })

const { likeTiers, defaultExportFormat } = useSystem()
const { shelves } = useSources()
const { uploadModalOpen, openUploadModal, closeUploadModal } = useNovelShellState()
const activeSourceShelf = computed(() => {
  const src = filters.value.source
  if (!src) return null
  const entry = shelves.value.find((s) => s.source === src)
  if (!entry || entry.shelf.intake_action === 'none') return null
  return entry
})
const activeAuthorLabel = computed(() => {
  const aid = filters.value.author_id
  if (aid == null) return null
  return novels.value.find((n) => n.author_id === aid)?.author_name ?? null
})
const activeSeriesLabel = computed(() => {
  const sid = filters.value.series_id
  if (sid == null) return null
  return novels.value.find((n) => n.series_id === sid)?.series_name ?? null
})
const hasActiveQuery = computed(() => hasActiveStructuredQuery(filters.value))

const {
  isBatchMode: batchMode,
  matchedCount,
  matchedTruncated,
  countLoading,
  selectAllLoading,
  selectedCount,
  hasSelection,
  scope: batchScope,
  viewingSelected,
  selectedNovels,
  viewLoading,
  viewLoadingMore,
  viewHasMore,
  viewShownCount,
  viewTotalCount,
  toggleCard: toggleBatchCard,
  removeCard: removeBatchCard,
  isCardSelected,
  selectAllMatched,
  clearSelection: clearBatchSelection,
  clearSelectionInScope,
  toggleViewSelected,
  loadMoreSelected,
  patchSelectedNovel,
  patchSelectedNovelState,
} = useBatchMode(filters, {
  afterLayout: () => measure(),
})

const displayNovels = computed<Novel[]>(() =>
  viewingSelected.value ? selectedNovels.value : novels.value,
)

const stickyHeaderRef = ref<HTMLElement | null>(null)
const masonryContainerRef = ref<HTMLElement | null>(null)
const activeCardId = ref<string | null>(null)
const getCardKey = (novel: Novel): string => selectionKeyString(cardToSelectionKey(novel))

const tagPrefsQuery = useQuery({
  queryKey: queryKeys.tagPreferences(),
  queryFn: ({ signal }) => tagPreferenceApi.getTagPreferences(signal),
  staleTime: 60_000,
})
watch(
  () => tagPrefsQuery.error.value,
  (err) => {
    if (err) toast.error(getApiErrorMessage(err, '标签偏好加载失败'))
  },
)

const tagPreferences = computed<TagPreference[]>(() => tagPrefsQuery.data.value ?? [])
const hasFavouriteTags = computed(() =>
  tagPreferences.value.some((p) => p.preference === 'favourite'),
)

const tagPreferenceMap = computed<ReadonlyMap<string, TagPreference['preference']>>(() => {
  const map = new Map<string, TagPreference['preference']>()
  for (const p of tagPreferences.value) {
    if (!map.has(p.tag)) map.set(p.tag, p.preference)
  }
  return map
})

// ---- Modal visibility states (hosted in NovelModalsHost) ----
const deleteOpen = ref(false)
const tagModalOpen = ref(false)
const tagOperation = ref<'add_tags' | 'remove_tags'>('add_tags')
const exportOpen = ref(false)
const batchEditOpen = ref(false)
const editingNovel = ref<Novel | null>(null)
const aliasSuggestOpen = ref(false)
const aliasSuggestTargetTag = ref<string | undefined>(undefined)

function toggleViewExcluded() {
  viewingExcluded.value = !viewingExcluded.value
  window.scrollTo({ top: 0 })
}

watch(batchMode, (on) => {
  if (on) viewingExcluded.value = false
})

function estimateNovelCardHeight(novel: Novel, _index: number, colWidth: number): number {
  const innerW = Math.max(200, colWidth - 40)
  const titleLines = Math.max(1, Math.ceil(((novel.title?.length ?? 0) * 16) / innerW))
  const seriesH = novel.series_name || novel.series_id ? 24 : 0
  const tagCount = novel.tags?.length ?? 0
  const pillsPerRow = Math.max(1, Math.floor((innerW + 4) / 76))
  const tagsH = tagCount > 0 ? Math.ceil(tagCount / pillsPerRow) * 24 - 4 : 0
  return 91 + titleLines * 28 + 4 + seriesH + 32 + tagsH
}

const {
  columnCount,
  virtualItems,
  totalHeight,
  measureElement,
  itemStyle,
  measure,
} = useVirtualMasonry<Novel>(displayNovels, {
  containerRef: masonryContainerRef,
  headerRef: stickyHeaderRef,
  estimateSize: estimateNovelCardHeight,
  getItemKey: (novel) =>
    novel.is_series && novel.series_id != null ? `s:${novel.series_id}` : `n:${novel.id}`,
})

const handleLoadMore = () => {
  void loadMoreNovels()
}

const filterKey = computed(() => canonicalFilterKey(filters.value))
watch(filterKey, () => {
  viewingExcluded.value = false
  window.scrollTo({ top: 0 })
})

const handleLogoClick = () => {
  void resetFilters()
}

// ---- Batch bar & modal handlers ----
const scopeLabel = computed(() => `已勾选的 ${selectedCount.value} 篇`)

const handleBatchSelectAll = async () => {
  const result = await selectAllMatched()
  if (!result) return
  toast.success(`已将 ${result.added} 篇匹配小说加入选择（当前已选 ${selectedCount.value} 篇）`)
}

const handleBatchClearScope = async () => {
  const result = await clearSelectionInScope()
  if (!result) return
  if (result.remaining === 0) {
    toast.info(`已清空全部选择（${result.removed} 篇）`)
  } else {
    toast.info(
      `已清除当前范围勾选的 ${result.removed} 篇，` +
        `另有 ${result.remaining} 篇来自其他搜索仍保留在已选中`,
    )
  }
}

function handleBarClear() {
  if (viewingSelected.value) {
    clearBatchSelection()
  } else {
    void handleBatchClearScope()
  }
}

const handleBatchOperationSuccess = async (payload: {
  operation: string
  result: BatchOperationResult | BatchMetadataResult
}) => {
  const { operation, result } = payload
  if (operation === 'delete') {
    toast.success(`已删除 ${result.affected} 篇小说`)
  } else if (operation === 'add_tags') {
    toast.success(`已为 ${result.affected} 篇小说添加标签`)
  } else if (operation === 'remove_tags') {
    toast.success(`已从 ${result.affected} 篇小说移除标签`)
  } else if (operation === 'update_metadata') {
    const skipped = 'skipped' in result ? result.skipped : 0
    toast.success(
      `已修改 ${result.affected} 篇的作者/系列` +
        (skipped > 0 ? `（跳过 ${skipped} 篇只读/不可编辑书）` : ''),
    )
  }
  clearBatchSelection()
  await invalidateNovels()
}

const handleExportTaskSubmitted = (payload: { task_id: number; matched: number }) => {
  toast.info(
    `批量导出已提交为后台任务 #${payload.task_id}（共 ${payload.matched} 篇）。可关闭页面，到「任务管理」查看进度，完成后在任务队列中点击下载。`,
  )
  clearBatchSelection()
}

// ---- Card interaction handlers ----
const handleToggleActive = (key: string) => {
  activeCardId.value = activeCardId.value === key ? null : key
}

const applyNovelStateChange = (payload: NovelStateChange, authorId?: number) => {
  patchNovelStateInCache(payload, authorId)
  patchSelectedNovelState(payload, authorId)
}

const handleDownloadNovel = (novel: Novel) => {
  if (novel.is_series && novel.series_id != null) {
    downloadUrl(novelApi.seriesDownloadUrl(novel.series_id))
    return
  }
  downloadUrl(novelApi.downloadUrl(novel.id))
}

const handleToggleFavourite = async (novel: Novel) => {
  try {
    if (novel.is_series && novel.series_id != null) {
      await novelApi.toggleSeriesFavourite(novel.series_id)
      applyNovelStateChange({
        id: novel.id,
        field: 'is_favourite',
        value: !novel.is_favourite,
        seriesId: novel.series_id,
      })
      return
    }
    await novelApi.toggleFavourite(novel.id)
    applyNovelStateChange({
      id: novel.id,
      field: 'is_favourite',
      value: !novel.is_favourite,
    })
  } catch (err: unknown) {
    toast.error(getApiErrorMessage(err, '收藏操作失败'))
  }
}

const handleToggleFollow = async (novel: Novel) => {
  if (!novel.author_id) return
  try {
    await novelApi.toggleSpecialFollow(novel.author_id)
    applyNovelStateChange(
      {
        id: novel.id,
        field: 'is_special_follow',
        value: !novel.is_special_follow,
      },
      novel.author_id,
    )
  } catch (err: unknown) {
    toast.error(getApiErrorMessage(err, '追更操作失败'))
  }
}

function tagsEqual(a: readonly string[] | undefined, b: readonly string[] | undefined): boolean {
  const listA = a ?? []
  const listB = b ?? []
  if (listA.length !== listB.length) return false
  const sortedA = [...listA].sort()
  const sortedB = [...listB].sort()
  return sortedA.every((tag, idx) => tag === sortedB[idx])
}

const handleSetTagPreference = async (payload: {
  tag: string
  preference: 'favourite' | 'blocked' | null
}) => {
  const { tag, preference } = payload
  const existing = tagPreferences.value.find((p) => p.tag.toLowerCase() === tag.toLowerCase())
  try {
    if (preference === null) {
      if (!existing) return
      await tagPreferenceApi.deleteTagPreference(existing.id)
      toast.success(
        existing.preference === 'favourite'
          ? `已取消喜爱标签「${tag}」`
          : `已取消厌恶标签「${tag}」`,
      )
    } else if (existing) {
      if (existing.preference === preference) return
      await tagPreferenceApi.updateTagPreference(existing.id, preference)
      toast.success(
        preference === 'favourite' ? `已将「${tag}」设为喜爱标签` : `已将「${tag}」设为厌恶标签`,
      )
    } else {
      await tagPreferenceApi.setTagPreference(tag, preference)
      toast.success(
        preference === 'favourite' ? `已将「${tag}」设为喜爱标签` : `已将「${tag}」设为厌恶标签`,
      )
    }
    await queryClient.invalidateQueries({ queryKey: queryKeys.tagPreferences() })
    await invalidateNovels()
  } catch (err: unknown) {
    toast.error(getApiErrorMessage(err, '更新标签偏好失败'))
  }
}

const handleFindSimilarTag = (tag: string) => {
  aliasSuggestTargetTag.value = tag
  aliasSuggestOpen.value = true
}

const handleAliasSuggestClose = () => {
  aliasSuggestOpen.value = false
  aliasSuggestTargetTag.value = undefined
}

const handleAliasSuggestUpdated = () => {
  void queryClient.invalidateQueries({ queryKey: queryKeys.tagAliases() })
  void queryClient.invalidateQueries({ queryKey: queryKeys.tagPreferences() })
  void invalidateNovels()
}

const handleNovelUpdated = (updated: Novel) => {
  const prev = editingNovel.value
  const matchedEditing =
    prev != null &&
    prev.id === updated.id &&
    Boolean(prev.is_series) === Boolean(updated.is_series)
  if (matchedEditing) {
    editingNovel.value = updated
  }
  patchNovelInCache(updated)
  patchSelectedNovel(updated)
  const drilldownActive = filters.value.series_id != null || filters.value.author_id != null
  const relationChanged =
    matchedEditing &&
    (prev.series_id !== updated.series_id || prev.author_id !== updated.author_id)
  const tagsChanged = matchedEditing && !tagsEqual(prev.tags, updated.tags)
  const tagFilterActive =
    filters.value.tags.length > 0 ||
    filters.value.exclude_tags.length > 0 ||
    Boolean(filters.value.only_favourite_tags) ||
    shouldBypassBlockedTags(filters.value) !== false
  if (drilldownActive || relationChanged || (tagsChanged && tagFilterActive)) {
    void invalidateNovels()
  }
  void nextTick().then(measure)
}

const handleNovelDeleted = (payload: NovelDeletedPayload) => {
  const deletedSeriesId = payload.isSeries ? payload.seriesId : null
  const deletedKey = selectionKeyString(
    deletedSeriesId != null
      ? { kind: 'series', id: deletedSeriesId }
      : { kind: 'novel', id: payload.id },
  )
  removeNovelFromCache(payload.id, deletedSeriesId)
  removeBatchCard(
    deletedSeriesId != null
      ? { kind: 'series', id: deletedSeriesId }
      : { kind: 'novel', id: payload.id },
  )
  if (activeCardId.value === deletedKey) activeCardId.value = null
  if (editingNovel.value && getCardKey(editingNovel.value) === deletedKey) {
    editingNovel.value = null
  }
  void nextTick().then(measure)
  toast.success(deletedSeriesId != null ? '已删除系列' : '已删除小说')
}

const handleSourceFetched = (_payload: SourceFetchResponse) => {
  void invalidateNovels()
}

const handleUploaded = (summary: { created: number; duplicate: number; failed: number }) => {
  if (summary.created > 0 || summary.duplicate > 0) {
    void invalidateNovels()
    const parts: string[] = []
    if (summary.created > 0) parts.push(`新增 ${summary.created} 本`)
    if (summary.duplicate > 0) parts.push(`重复 ${summary.duplicate} 本`)
    toast.success(`上传完成：${parts.join('，')}`)
  }
}
</script>

<template>
  <div class="flex-1 flex flex-col min-w-0 h-full" @click="activeCardId = null">
    <div ref="stickyHeaderRef" class="sticky top-0 z-20">
      <NovelHeader
        :filters="filters"
        :author-label="activeAuthorLabel"
        :series-label="activeSeriesLabel"
        :has-favourite-tags="hasFavouriteTags"
        @search="(q?: string) => void handleSearch(q)"
        @select-history="(item: SearchHistory) => void handleHistorySelect(item)"
        @remove-chip="(field, value) => void removeFilterChip(field, value)"
        @toggle-only-favourite-tags="void toggleOnlyFavouriteTags()"
        @clear-all="void resetFilters()"
        @toggle-sidebar="emit('toggle-sidebar')"
        @logo-click="handleLogoClick"
      />
      <SourceShelfBar
        v-if="!batchMode && activeSourceShelf"
        :shelf="activeSourceShelf.shelf"
        :source="activeSourceShelf.source"
        :display-name="activeSourceShelf.displayName"
        @upload="openUploadModal()"
        @fetched="handleSourceFetched"
      />
      <ExclusionBar
        v-if="(hasActiveQuery || Boolean(filters.source)) && (hasExcluded || viewingExcluded)"
        :is-viewing-excluded="viewingExcluded"
        :interactive="!batchMode"
        @toggle-view-excluded="toggleViewExcluded"
      />
      <BatchBar
        v-if="batchMode"
        :matched-count="matchedCount"
        :matched-truncated="matchedTruncated"
        :count-loading="countLoading"
        :select-all-loading="selectAllLoading"
        :selected-count="selectedCount"
        :has-selection="hasSelection"
        :is-viewing-selected="viewingSelected"
        @select-all="handleBatchSelectAll"
        @clear="handleBarClear"
        @toggle-view-selected="toggleViewSelected"
        @edit="batchEditOpen = true"
        @export="exportOpen = true"
        @add-tags="tagOperation = 'add_tags'; tagModalOpen = true"
        @remove-tags="tagOperation = 'remove_tags'; tagModalOpen = true"
        @delete="deleteOpen = true"
      />
      <SeriesBar
        v-if="filters.series_id != null && !batchMode"
        :series-id="filters.series_id"
        :series-label="activeSeriesLabel"
        :default-export-format="defaultExportFormat"
      />
    </div>

    <main class="w-full max-w-7xl mx-auto px-4 sm:px-6 lg:px-8 py-8 flex-grow [overflow-anchor:none]">
      <ErrorAlert :message="error" />

      <div
        v-if="viewingSelected"
        class="mb-4 text-xs text-blue-700 bg-blue-50 border border-blue-200 rounded-md px-3 py-2"
      >
        <template v-if="viewLoading">正在加载已选小说…</template>
        <template v-else>
          正在查看已选的小说（已展示 {{ viewShownCount }} / 共 {{ viewTotalCount }} 篇）。
          点击卡片即可取消勾选并立即从该列表移除；点「返回搜索列表」回到筛选列表。
        </template>
      </div>

      <div
        v-if="viewingExcluded"
        class="mb-4 text-xs text-amber-800 bg-amber-50 border border-amber-200 rounded-md px-3 py-2"
      >
        <template v-if="loading && novels.length === 0">正在加载被排除的小说…</template>
        <template v-else>
          正在查看本次搜索中被排除的小说（已加载 {{ novels.length }} 篇）。
          点「返回浏览列表」回到筛选列表。
        </template>
      </div>

      <div
        v-if="displayNovels.length > 0"
        ref="masonryContainerRef"
        class="relative w-full [overflow-anchor:none]"
        :style="{ height: `${totalHeight}px` }"
        data-testid="masonry-grid"
      >
        <div
          v-for="vItem in virtualItems"
          :key="String(vItem.key)"
          :data-index="vItem.index"
          :ref="measureElement"
          :style="itemStyle(vItem)"
        >
          <NovelCard
            v-if="displayNovels[vItem.index]"
            :novel="displayNovels[vItem.index]!"
            :is-active="activeCardId === getCardKey(displayNovels[vItem.index]!)"
            :tag-preference-map="tagPreferenceMap"
            :tag-preferences="tagPreferences"
            :like-tiers="likeTiers"
            :default-export-format="defaultExportFormat"
            :batch-mode="batchMode"
            :batch-selected="isCardSelected(displayNovels[vItem.index]!)"
            @toggle-active="handleToggleActive"
            @toggle-batch-select="toggleBatchCard"
            @search="(type: string, value: string | number) => void handleCardSearch(type, value)"
            @exclude-tag="(tag: string) => void handleCardSearch('exclude_tag', tag)"
            @set-tag-preference="(payload) => void handleSetTagPreference(payload)"
            @find-similar-tag="handleFindSimilarTag"
            @toggle-favourite="(n) => void handleToggleFavourite(n)"
            @toggle-follow="(n) => void handleToggleFollow(n)"
            @download="handleDownloadNovel"
            @edit="editingNovel = $event"
          />
        </div>
      </div>

      <div
        v-else-if="loading || viewLoading"
        class="grid gap-6"
        :style="{ gridTemplateColumns: `repeat(${columnCount}, minmax(0, 1fr))` }"
        data-testid="masonry-skeleton"
      >
        <CardSkeleton v-for="n in columnCount * 2" :key="n" />
      </div>

      <EmptyState v-else-if="!loading && !viewLoading" />

      <LoadMore
        v-if="!viewingSelected"
        :loading="loading"
        :no-more-data="noMoreData"
        :has-data="novels.length > 0"
        @load-more="handleLoadMore"
      />
      <LoadMore
        v-else
        :loading="viewLoadingMore"
        :no-more-data="!viewHasMore"
        :has-data="viewShownCount > 0"
        @load-more="loadMoreSelected"
      />
    </main>

    <NovelModalsHost
      :delete-open="deleteOpen"
      :tag-modal-open="tagModalOpen"
      :tag-operation="tagOperation"
      :batch-edit-open="batchEditOpen"
      :export-open="exportOpen"
      :editing-novel="editingNovel"
      :upload-open="uploadModalOpen"
      :batch-scope="batchScope"
      :scope-label="scopeLabel"
      :merge-series="!isSeriesDrilldown"
      @close-delete="deleteOpen = false"
      @close-tag="tagModalOpen = false"
      @close-batch-edit="batchEditOpen = false"
      @close-export="exportOpen = false"
      @close-edit="editingNovel = null"
      @close-upload="closeUploadModal()"
      @batch-success="(payload) => void handleBatchOperationSuccess(payload)"
      @export-task-submitted="handleExportTaskSubmitted"
      @novel-updated="handleNovelUpdated"
      @novel-deleted="handleNovelDeleted"
      @uploaded="handleUploaded"
      @error="toast.error"
    />
    <AliasSuggestModal
      :is-open="aliasSuggestOpen"
      :target-tag="aliasSuggestTargetTag"
      @close="handleAliasSuggestClose"
      @updated="handleAliasSuggestUpdated"
    />
  </div>
</template>
