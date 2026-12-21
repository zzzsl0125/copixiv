import { computed, nextTick, ref, toValue, watch, type MaybeRefOrGetter } from 'vue'
import { useQuery } from '@tanstack/vue-query'
import { getApiErrorMessage, novelApi, queryKeys } from '../api'
import { hasActiveStructuredQuery, shouldBypassBlockedTags } from '../config'
import {
  cardToSelectionKey,
  selectionKeyString,
  type BatchScope,
  type GetNovelsParams,
  type Novel,
  type NovelFilters,
  type OrderBy,
  type SelectionKey,
} from '../types'
import { useNovelShellState } from './useNovelShellState'
import { useSystem } from './useSystem'
import { useToast } from './useToast'

export interface UseBatchModeOptions {
  /** 布局重测回调（页面传入 useVirtualMasonry 的 measure）。 */
  afterLayout?: () => void
}

type CardTarget = Pick<Novel, 'id' | 'is_series' | 'series_id'> | SelectionKey

/**
 * Batch-mode state machine backed by shared typed selection sets
 * (`selectedNovelIds`, `selectedSeriesIds`), Vue Query count, and a paged
 * "view selected" collection view.
 */
export function useBatchMode(
  filtersInput: MaybeRefOrGetter<NovelFilters>,
  options?: UseBatchModeOptions,
) {
  const shell = useNovelShellState()
  const toast = useToast()
  const { browseDefaults } = useSystem()
  const pageSize = computed(() => browseDefaults.value.page_size)

  const filters = computed(() => toValue(filtersInput))
  const isBatchMode = shell.isBatchMode
  const selectedNovelIds = shell.selectedNovelIds
  const selectedSeriesIds = shell.selectedSeriesIds
  const selectAllLoading = ref(false)

  const countParams = computed<Omit<GetNovelsParams, 'cursor' | 'per_page'>>(() => ({
    view: filters.value.view,
    source: filters.value.source,
    series_id: filters.value.series_id,
    author_id: filters.value.author_id,
    tags: filters.value.tags.length > 0 ? filters.value.tags : undefined,
    source_key: filters.value.source_key,
    q: filters.value.q.trim() || undefined,
    has_epub: filters.value.has_epub,
    min_like: filters.value.min_like,
    min_text: filters.value.min_text,
    exclude_blocked: shouldBypassBlockedTags(filters.value),
  }))

  const countQuery = useQuery({
    queryKey: computed(() => queryKeys.novelsCount(countParams.value)),
    queryFn: ({ signal }) => novelApi.countNovels(countParams.value, signal),
    enabled: isBatchMode,
    staleTime: 10_000,
  })

  const matchedCount = computed(() => countQuery.data.value?.total ?? 0)
  const matchedTruncated = computed(() => countQuery.data.value?.truncated ?? false)
  const countLoading = computed(() => countQuery.isFetching.value)

  /** Current filters actively narrow the list (vs. browsing the whole library). */
  const hasFilter = computed(
    () =>
      hasActiveStructuredQuery(filters.value) ||
      Boolean(filters.value.min_like) ||
      Boolean(filters.value.min_text),
  )

  const selectedCount = computed(() => selectedNovelIds.value.size + selectedSeriesIds.value.size)
  const hasSelection = computed(() => selectedCount.value > 0)

  /** Effective typed API scope — null when nothing is selected. */
  const scope = computed<BatchScope | null>(() => {
    if (!hasSelection.value) return null
    return {
      novel_ids: [...selectedNovelIds.value],
      series_ids: [...selectedSeriesIds.value],
    }
  })

  // ---- 「查看已选」分页视图状态 ----
  const viewingSelected = ref(false)
  const viewItems = ref<SelectionKey[]>([])
  const selectedNovels = ref<Novel[]>([])
  const viewOffset = ref(0)
  const viewSorting = ref(false)
  const viewPageLoading = ref(false)
  const viewLoadingMore = ref(false)
  let viewSeq = 0

  const viewLoading = computed(() => viewSorting.value || viewPageLoading.value)
  const viewHasMore = computed(() => viewOffset.value < viewItems.value.length)
  const viewShownCount = computed(() => selectedNovels.value.length)
  const viewTotalCount = computed(() => viewItems.value.length)

  function currentSelectionKeys(): SelectionKey[] {
    return [
      ...[...selectedNovelIds.value].map((id): SelectionKey => ({ kind: 'novel', id })),
      ...[...selectedSeriesIds.value].map((id): SelectionKey => ({ kind: 'series', id })),
    ]
  }

  function pruneStaleKeys(staleKeys: Iterable<SelectionKey>) {
    const nextNovels = new Set(selectedNovelIds.value)
    const nextSeries = new Set(selectedSeriesIds.value)
    let novelsChanged = false
    let seriesChanged = false
    for (const key of staleKeys) {
      if (key.kind === 'series') {
        if (nextSeries.delete(key.id)) seriesChanged = true
      } else if (nextNovels.delete(key.id)) {
        novelsChanged = true
      }
    }
    if (novelsChanged) selectedNovelIds.value = nextNovels
    if (seriesChanged) selectedSeriesIds.value = nextSeries
  }

  function resetSelectedView() {
    viewSeq++
    viewingSelected.value = false
    viewSorting.value = false
    viewPageLoading.value = false
    viewLoadingMore.value = false
    viewItems.value = []
    selectedNovels.value = []
    viewOffset.value = 0
  }

  async function closeView() {
    resetSelectedView()
    await nextTick()
    options?.afterLayout?.()
  }

  /** `random` 在已选集合视图内禁用（保持勾选顺序），其余排序字段原样透传。 */
  function scopeOrderBy(): Exclude<OrderBy, 'random'> | undefined {
    const o = filters.value.order_by
    return o === 'random' ? undefined : o
  }

  async function fetchSelectedPage(seq: number) {
    while (viewOffset.value < viewItems.value.length) {
      const pageKeys = viewItems.value.slice(viewOffset.value, viewOffset.value + pageSize.value)
      if (pageKeys.length === 0) return
      const result = await novelApi.getNovelsByIds({ items: pageKeys })
      if (seq !== viewSeq) return

      const returnedKeySet = new Set(
        result.novels.map((n) => selectionKeyString(cardToSelectionKey(n))),
      )
      const missingKeys = pageKeys.filter((k) => !returnedKeySet.has(selectionKeyString(k)))
      if (missingKeys.length > 0) {
        const missingSet = new Set(missingKeys.map(selectionKeyString))
        viewItems.value = viewItems.value.filter((k) => !missingSet.has(selectionKeyString(k)))
        pruneStaleKeys(missingKeys)
      }

      const activeKeySet = new Set(viewItems.value.map(selectionKeyString))
      const keptCount = pageKeys.filter((k) => activeKeySet.has(selectionKeyString(k))).length
      viewOffset.value += keptCount
      const added = result.novels.filter((n) =>
        activeKeySet.has(selectionKeyString(cardToSelectionKey(n))),
      )
      selectedNovels.value.push(...added)

      if (added.length > 0 || viewOffset.value >= viewItems.value.length) break
    }
  }

  async function startSelectedPages(keys: SelectionKey[], seq: number) {
    viewItems.value = [...keys]
    selectedNovels.value = []
    viewOffset.value = 0
    viewLoadingMore.value = false
    if (viewItems.value.length === 0) {
      viewPageLoading.value = false
      return
    }
    viewPageLoading.value = true
    try {
      await fetchSelectedPage(seq)
    } finally {
      if (seq === viewSeq) viewPageLoading.value = false
    }
  }

  async function reloadSelectedItems(seq: number): Promise<boolean> {
    const allKeys = currentSelectionKeys()
    if (allKeys.length === 0) return false
    const orderBy = scopeOrderBy()
    viewSorting.value = true
    try {
      let sortedKeys = allKeys
      if (orderBy) {
        const result = await novelApi.sortNovelIds(
          {
            novel_ids: [...selectedNovelIds.value],
            series_ids: [...selectedSeriesIds.value],
          },
          orderBy,
          filters.value.order_direction,
        )
        if (seq !== viewSeq) return false
        const returnedItems = result.items ?? []
        const validSet = new Set(returnedItems.map(selectionKeyString))
        const stale = allKeys.filter((k) => !validSet.has(selectionKeyString(k)))
        if (stale.length > 0) pruneStaleKeys(stale)
        sortedKeys = returnedItems
      }
      await startSelectedPages(sortedKeys, seq)
      if (seq !== viewSeq) return false
      if (selectedCount.value === 0) {
        await closeView()
        return false
      }
      return true
    } finally {
      if (seq === viewSeq) viewSorting.value = false
    }
  }

  async function refreshSelectedView(errorFallback: string) {
    const seq = ++viewSeq
    try {
      const active = await reloadSelectedItems(seq)
      if (!active) return
      window.scrollTo({ top: 0 })
      await nextTick()
      options?.afterLayout?.()
    } catch (err: unknown) {
      if (seq !== viewSeq) return
      toast.error(getApiErrorMessage(err, errorFallback))
      await closeView()
    }
  }

  async function toggleViewSelected() {
    if (viewingSelected.value) {
      await closeView()
      return
    }
    if (selectedCount.value === 0) return
    viewingSelected.value = true
    await refreshSelectedView('加载已选小说失败')
  }

  async function loadMoreSelected() {
    if (!viewingSelected.value || !viewHasMore.value || viewLoadingMore.value || viewLoading.value) {
      return
    }
    const seq = viewSeq
    viewLoadingMore.value = true
    try {
      await fetchSelectedPage(seq)
      if (seq === viewSeq && selectedCount.value === 0) {
        await closeView()
      }
    } catch (err: unknown) {
      if (seq !== viewSeq) return
      toast.error(getApiErrorMessage(err, '加载更多已选小说失败'))
    } finally {
      if (seq === viewSeq) viewLoadingMore.value = false
    }
  }

  function removeKeyFromView(key: SelectionKey) {
    const targetStr = selectionKeyString(key)
    const idx = viewItems.value.findIndex((k) => selectionKeyString(k) === targetStr)
    if (idx === -1) return
    viewItems.value.splice(idx, 1)
    if (idx < viewOffset.value) {
      viewOffset.value -= 1
      selectedNovels.value = selectedNovels.value.filter(
        (n) => selectionKeyString(cardToSelectionKey(n)) !== targetStr,
      )
    }
  }

  function syncViewAfterRemoval(removedKeys: Iterable<SelectionKey>) {
    if (!viewingSelected.value) return
    for (const key of removedKeys) {
      removeKeyFromView(key)
    }
    if (selectedCount.value === 0) {
      void closeView()
      return
    }
    if (selectedNovels.value.length === 0 && viewHasMore.value) {
      void loadMoreSelected()
    }
    void nextTick().then(() => options?.afterLayout?.())
  }

  function enter() {
    shell.enterBatchMode()
  }

  function exit() {
    const wasBatchMode = isBatchMode.value
    shell.exitBatchMode()
    if (viewingSelected.value) {
      if (wasBatchMode) resetSelectedView()
      else void closeView()
    }
  }

  function clearSelection() {
    shell.clearSelection()
    if (viewingSelected.value) void closeView()
  }

  async function clearSelectionInScope() {
    const totalSelected = selectedCount.value
    if (totalSelected === 0) return null
    if (!hasFilter.value) {
      shell.clearSelection()
      if (viewingSelected.value) void closeView()
      return { removed: totalSelected, remaining: 0 }
    }
    try {
      const result = await novelApi.matchNovelIds({
        ...countParams.value,
        novel_ids: [...selectedNovelIds.value],
        series_ids: [...selectedSeriesIds.value],
      })
      const nextNovels = new Set(selectedNovelIds.value)
      const nextSeries = new Set(selectedSeriesIds.value)
      const removedKeys: SelectionKey[] = []
      for (const id of result.matching_novel_ids ?? []) {
        if (nextNovels.delete(id)) removedKeys.push({ kind: 'novel', id })
      }
      for (const id of result.matching_series_ids ?? []) {
        if (nextSeries.delete(id)) removedKeys.push({ kind: 'series', id })
      }
      selectedNovelIds.value = nextNovels
      selectedSeriesIds.value = nextSeries
      syncViewAfterRemoval(removedKeys)
      return { removed: removedKeys.length, remaining: nextNovels.size + nextSeries.size }
    } catch (err: unknown) {
      toast.error(getApiErrorMessage(err, '清除选择失败'))
      return null
    }
  }

  async function selectAllMatched() {
    if (selectAllLoading.value) return null
    selectAllLoading.value = true
    try {
      const result = await novelApi.getNovelIds(countParams.value)
      const nextNovels = new Set(selectedNovelIds.value)
      const nextSeries = new Set(selectedSeriesIds.value)
      let added = 0
      for (const id of result.novel_ids ?? []) {
        if (!nextNovels.has(id)) {
          nextNovels.add(id)
          added++
        }
      }
      for (const id of result.series_ids ?? []) {
        if (!nextSeries.has(id)) {
          nextSeries.add(id)
          added++
        }
      }
      selectedNovelIds.value = nextNovels
      selectedSeriesIds.value = nextSeries
      return { added, total: result.total }
    } catch (err: unknown) {
      toast.error(getApiErrorMessage(err, '全选匹配失败'))
      return null
    } finally {
      selectAllLoading.value = false
    }
  }

  function isCardSelected(target: CardTarget): boolean {
    const key = cardToSelectionKey(target)
    return key.kind === 'series'
      ? selectedSeriesIds.value.has(key.id)
      : selectedNovelIds.value.has(key.id)
  }

  function removeCard(target: CardTarget) {
    const key = cardToSelectionKey(target)
    if (key.kind === 'series') {
      if (!selectedSeriesIds.value.has(key.id)) return
      const next = new Set(selectedSeriesIds.value)
      next.delete(key.id)
      selectedSeriesIds.value = next
    } else {
      if (!selectedNovelIds.value.has(key.id)) return
      const next = new Set(selectedNovelIds.value)
      next.delete(key.id)
      selectedNovelIds.value = next
    }
    syncViewAfterRemoval([key])
  }

  function toggleCard(target: CardTarget) {
    const key = cardToSelectionKey(target)
    if (isCardSelected(key)) {
      removeCard(key)
      return
    }
    if (key.kind === 'series') {
      const next = new Set(selectedSeriesIds.value)
      next.add(key.id)
      selectedSeriesIds.value = next
    } else {
      const next = new Set(selectedNovelIds.value)
      next.add(key.id)
      selectedNovelIds.value = next
    }
  }

  function patchSelectedNovel(updated: Novel) {
    const targetStr = selectionKeyString(cardToSelectionKey(updated))
    const index = selectedNovels.value.findIndex(
      (novel) => selectionKeyString(cardToSelectionKey(novel)) === targetStr,
    )
    if (index >= 0) selectedNovels.value[index] = updated
  }

  function patchSelectedNovelState(
    payload: {
      id: number
      field: 'is_favourite' | 'is_special_follow'
      value: boolean
      seriesId?: number | null
    },
    authorId?: number,
  ) {
    for (const novel of selectedNovels.value) {
      if (payload.field === 'is_special_follow' && authorId !== undefined) {
        if (novel.author_id === authorId) {
          novel.is_special_follow = payload.value
        }
      } else if (
        payload.field === 'is_favourite' &&
        payload.seriesId != null &&
        novel.is_series &&
        novel.series_id === payload.seriesId
      ) {
        novel.is_favourite = payload.value
      } else if (!novel.is_series && novel.id === payload.id) {
        novel[payload.field] = payload.value
      }
    }
  }

  watch(isBatchMode, (on) => {
    if (on) {
      void nextTick().then(() => options?.afterLayout?.())
      return
    }
    void closeView()
  })

  watch(hasSelection, (has) => {
    if (!has && viewingSelected.value) void closeView()
  })

  watch(
    viewingSelected,
    (active) => {
      shell.isInCollectionView.value = active
    },
    { immediate: true },
  )

  watch(
    [() => filters.value.order_by, () => filters.value.order_direction],
    ([o, d], [po, pd]) => {
      if (o === po && d === pd) return
      if (!viewingSelected.value) return
      void refreshSelectedView('重新排序失败')
    },
  )

  return {
    isBatchMode,
    selectedNovelIds,
    selectedSeriesIds,
    matchedCount,
    matchedTruncated,
    countLoading,
    selectAllLoading,
    hasFilter,
    selectedCount,
    hasSelection,
    scope,
    viewingSelected,
    selectedNovels,
    viewLoading,
    viewLoadingMore,
    viewHasMore,
    viewShownCount,
    viewTotalCount,
    enter,
    exit,
    toggleCard,
    removeCard,
    isCardSelected,
    selectAllMatched,
    clearSelection,
    clearSelectionInScope,
    toggleViewSelected,
    loadMoreSelected,
    patchSelectedNovel,
    patchSelectedNovelState,
  }
}

export type BatchMode = ReturnType<typeof useBatchMode>
