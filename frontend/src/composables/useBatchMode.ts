import { computed, nextTick, ref, toValue, watch, type MaybeRefOrGetter } from 'vue'
import {
  type InfiniteData,
  useInfiniteQuery,
  useQuery,
  useQueryClient,
} from '@tanstack/vue-query'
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

interface SelectedPageData {
  novels: Novel[]
  nextOffset: number
}

/**
 * Batch-mode state machine backed by typed selection sets
 * (`selectedNovelIds`, `selectedSeriesIds`) and Vue Query for count,
 * selected-collection ordering, and paginated selected-collection fetching.
 */
export function useBatchMode(
  filtersInput: MaybeRefOrGetter<NovelFilters>,
  options?: UseBatchModeOptions,
) {
  const queryClient = useQueryClient()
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
    exclude_tags: filters.value.exclude_tags.length > 0 ? filters.value.exclude_tags : undefined,
    only_favourite_tags: filters.value.only_favourite_tags ? true : undefined,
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

  const hasFilter = computed(
    () =>
      hasActiveStructuredQuery(filters.value) ||
      Boolean(filters.value.source) ||
      Boolean(filters.value.min_like) ||
      Boolean(filters.value.min_text),
  )

  const selectedCount = computed(() => selectedNovelIds.value.size + selectedSeriesIds.value.size)
  const hasSelection = computed(() => selectedCount.value > 0)

  const scope = computed<BatchScope | null>(() => {
    if (!hasSelection.value) return null
    return {
      novel_ids: [...selectedNovelIds.value],
      series_ids: [...selectedSeriesIds.value],
    }
  })

  // ---- 「查看已选」Vue Query 分页视图 ----
  const viewingSelected = ref(false)
  const viewSessionId = ref(0)
  const snapshotKeys = ref<SelectionKey[]>([])

  function currentSelectionKeys(): SelectionKey[] {
    return [
      ...[...selectedNovelIds.value].map((id): SelectionKey => ({ kind: 'novel', id })),
      ...[...selectedSeriesIds.value].map((id): SelectionKey => ({ kind: 'series', id })),
    ]
  }

  function isCardSelected(target: CardTarget): boolean {
    const key = cardToSelectionKey(target)
    return key.kind === 'series'
      ? selectedSeriesIds.value.has(key.id)
      : selectedNovelIds.value.has(key.id)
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

  const activeOrderBy = computed<Exclude<OrderBy, 'random'> | undefined>(() =>
    filters.value.order_by === 'random' ? undefined : filters.value.order_by,
  )
  const activeOrderDir = computed(() => filters.value.order_direction)

  const sortEnabled = computed(
    () => viewingSelected.value && activeOrderBy.value !== undefined && snapshotKeys.value.length > 0,
  )

  const sortQuery = useQuery({
    queryKey: computed(() =>
      queryKeys.selectedOrder(
        viewSessionId.value,
        activeOrderBy.value ?? 'random',
        activeOrderDir.value,
      ),
    ),
    enabled: sortEnabled,
    staleTime: Infinity,
    retry: false,
    queryFn: async ({ signal }) => {
      const orderBy = activeOrderBy.value
      const currentKeys = snapshotKeys.value.filter(isCardSelected)
      if (!orderBy || currentKeys.length === 0) return [] as SelectionKey[]
      const novelIds = currentKeys.filter((k) => k.kind === 'novel').map((k) => k.id)
      const seriesIds = currentKeys.filter((k) => k.kind === 'series').map((k) => k.id)
      const result = await novelApi.sortNovelIds(
        { novel_ids: novelIds, series_ids: seriesIds },
        orderBy,
        activeOrderDir.value,
        signal,
      )
      const returned = result.items ?? []
      const validSet = new Set(returned.map(selectionKeyString))
      const stale = currentKeys.filter((k) => !validSet.has(selectionKeyString(k)))
      if (stale.length > 0) pruneStaleKeys(stale)
      return returned
    },
  })

  const baseOrderedKeys = computed<SelectionKey[]>(() => {
    if (!viewingSelected.value) return []
    if (activeOrderBy.value === undefined) return snapshotKeys.value
    return sortQuery.data.value ?? []
  })

  const pagesEnabled = computed(
    () =>
      viewingSelected.value &&
      (activeOrderBy.value === undefined || sortQuery.isSuccess.value) &&
      baseOrderedKeys.value.length > 0,
  )

  const pagesQuery = useInfiniteQuery({
    queryKey: computed(() =>
      queryKeys.selectedPages(
        viewSessionId.value,
        activeOrderBy.value ?? 'random',
        activeOrderDir.value,
        pageSize.value,
      ),
    ),
    enabled: pagesEnabled,
    staleTime: Infinity,
    retry: false,
    initialPageParam: 0,
    queryFn: async ({ pageParam, signal }): Promise<SelectedPageData> => {
      const allKeys = baseOrderedKeys.value
      let offset = pageParam
      while (offset < allKeys.length) {
        const slice = allKeys.slice(offset, offset + pageSize.value)
        offset += slice.length
        const activeSlice = slice.filter(isCardSelected)
        if (activeSlice.length === 0) continue

        const res = await novelApi.getNovelsByIds({ items: activeSlice }, signal)
        const returnedSet = new Set(
          res.novels.map((n) => selectionKeyString(cardToSelectionKey(n))),
        )
        const missing = activeSlice.filter((k) => !returnedSet.has(selectionKeyString(k)))
        if (missing.length > 0) pruneStaleKeys(missing)

        if (res.novels.length > 0 || offset >= allKeys.length) {
          return { novels: res.novels, nextOffset: offset }
        }
      }
      return { novels: [], nextOffset: allKeys.length }
    },
    getNextPageParam: (lastPage) =>
      lastPage.nextOffset < baseOrderedKeys.value.length ? lastPage.nextOffset : undefined,
  })

  const selectedNovels = computed<Novel[]>(() => {
    if (!viewingSelected.value) return []
    const raw = pagesQuery.data.value?.pages.flatMap((p) => p.novels) ?? []
    return raw.filter((n) => isCardSelected(n))
  })

  const viewLoading = computed(
    () =>
      viewingSelected.value &&
      ((sortEnabled.value && sortQuery.isPending.value) ||
        (pagesEnabled.value && pagesQuery.isPending.value)),
  )
  const viewLoadingMore = computed(() => pagesQuery.isFetchingNextPage.value)
  const viewHasMore = computed(() => Boolean(pagesQuery.hasNextPage.value))
  const viewShownCount = computed(() => selectedNovels.value.length)
  const viewTotalCount = computed(() =>
    baseOrderedKeys.value.filter((k) => isCardSelected(k)).length,
  )

  function resetSelectedView() {
    viewingSelected.value = false
    snapshotKeys.value = []
    viewSessionId.value += 1
  }

  async function closeView() {
    resetSelectedView()
    await nextTick()
    options?.afterLayout?.()
  }

  watch(
    () => sortQuery.error.value,
    (err) => {
      if (!err || !viewingSelected.value) return
      toast.error(getApiErrorMessage(err, '加载已选小说失败'))
      void closeView()
    },
  )

  watch(
    () => pagesQuery.error.value,
    (err) => {
      if (!err || !viewingSelected.value) return
      // Initial page failure closes view; load-more failure keeps loaded items for retry.
      toast.error(getApiErrorMessage(err, '加载已选小说失败'))
      if (!pagesQuery.data.value) {
        void closeView()
      }
    },
  )

  // When a page settles with zero remaining selected cards and more pages exist, auto-load next.
  watch(
    [viewingSelected, viewShownCount, viewHasMore, viewLoading, viewLoadingMore],
    ([active, shown, hasMore, loading, loadingMore]) => {
      if (!active || loading || loadingMore) return
      if (shown === 0 && hasMore && hasSelection.value) {
        void pagesQuery.fetchNextPage()
      }
    },
  )

  // Notify layout when first page arrives or sort changes finish.
  watch(
    () => pagesQuery.dataUpdatedAt.value,
    (ts) => {
      if (ts > 0 && viewingSelected.value) {
        void nextTick().then(() => options?.afterLayout?.())
      }
    },
  )

  async function toggleViewSelected() {
    if (viewingSelected.value) {
      await closeView()
      return
    }
    if (selectedCount.value === 0) return
    snapshotKeys.value = currentSelectionKeys()
    viewSessionId.value += 1
    viewingSelected.value = true
    window.scrollTo({ top: 0 })
    await nextTick()
    options?.afterLayout?.()
  }

  async function loadMoreSelected() {
    if (!viewingSelected.value || !viewHasMore.value || viewLoadingMore.value || viewLoading.value) {
      return
    }
    try {
      await pagesQuery.fetchNextPage()
    } catch (err: unknown) {
      toast.error(getApiErrorMessage(err, '加载更多已选小说失败'))
    }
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
      let removed = 0
      for (const id of result.matching_novel_ids ?? []) {
        if (nextNovels.delete(id)) removed++
      }
      for (const id of result.matching_series_ids ?? []) {
        if (nextSeries.delete(id)) removed++
      }
      selectedNovelIds.value = nextNovels
      selectedSeriesIds.value = nextSeries
      return { removed, remaining: nextNovels.size + nextSeries.size }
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
    if (viewingSelected.value) {
      void nextTick().then(() => options?.afterLayout?.())
    }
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
    queryClient.setQueriesData<InfiniteData<SelectedPageData>>(
      { queryKey: ['novels', 'selected-pages'] },
      (old) => {
        if (!old) return old
        return {
          ...old,
          pages: old.pages.map((page) => ({
            ...page,
            novels: page.novels.map((n) =>
              selectionKeyString(cardToSelectionKey(n)) === targetStr ? updated : n,
            ),
          })),
        }
      },
    )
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
    queryClient.setQueriesData<InfiniteData<SelectedPageData>>(
      { queryKey: ['novels', 'selected-pages'] },
      (old) => {
        if (!old) return old
        return {
          ...old,
          pages: old.pages.map((page) => ({
            ...page,
            novels: page.novels.map((n) => {
              if (payload.field === 'is_special_follow' && authorId !== undefined) {
                return n.author_id === authorId ? { ...n, is_special_follow: payload.value } : n
              }
              if (payload.field === 'is_favourite' && payload.seriesId != null) {
                return n.is_series && n.series_id === payload.seriesId
                  ? { ...n, is_favourite: payload.value }
                  : n
              }
              return !n.is_series && n.id === payload.id
                ? { ...n, [payload.field]: payload.value }
                : n
            }),
          })),
        }
      },
    )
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
