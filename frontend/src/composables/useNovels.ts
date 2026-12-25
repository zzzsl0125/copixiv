import { computed, toValue, type MaybeRefOrGetter } from 'vue'
import { type InfiniteData, useInfiniteQuery, useQueryClient } from '@tanstack/vue-query'
import { getApiErrorMessage, novelApi, queryKeys } from '../api'
import { hasActiveStructuredQuery, shouldBypassBlockedTags } from '../config'
import type { GetNovelsParams, Novel, NovelFilters, NovelListResult } from '../types'
import { useNovelQueryState } from './useNovelQueryState'
import { useNovelShellState } from './useNovelShellState'
import { useSystem } from './useSystem'

export function useNovels(options?: { onlyBlocked?: MaybeRefOrGetter<boolean> }) {
  const queryClient = useQueryClient()
  const {
    filters,
    activeSection,
    navigateToSection,
    navigateSearch,
    navigateHistoryItem,
    removeFilterChip,
    navigateCardSearch,
    toggleOnlyFavouriteTags,
  } = useNovelQueryState()
  const { refreshNonce } = useNovelShellState()
  const { browseDefaults, isReady: isSystemReady } = useSystem()
  const pageSize = computed(() => browseDefaults.value.page_size)

  const onlyBlocked = computed(() => Boolean(toValue(options?.onlyBlocked)))
  const isSeriesDrilldown = computed(() => filters.value.series_id != null)

  // Cold-start default browse waits until systemConfig settles so we issue a single
  // request with server-configured default thresholds/order_by instead of double-fetching.
  const queryEnabled = computed(
    () => hasActiveStructuredQuery(filters.value) || isSystemReady.value,
  )

  const listParams = computed<Omit<GetNovelsParams, 'cursor' | 'per_page'>>(() => ({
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
    order_by: filters.value.order_by,
    order_direction: filters.value.order_direction,
    min_like: filters.value.min_like,
    min_text: filters.value.min_text,
    exclude_blocked: onlyBlocked.value ? undefined : shouldBypassBlockedTags(filters.value),
    only_blocked: onlyBlocked.value || undefined,
  }))

  const query = useInfiniteQuery({
    queryKey: computed(() => [
      ...queryKeys.novelsList(listParams.value, refreshNonce.value),
      pageSize.value,
    ]),
    enabled: queryEnabled,
    queryFn: async ({ pageParam, signal }) => {
      const hasUserSearch = hasActiveStructuredQuery(filters.value)
      const result = await novelApi.getNovels(
        {
          ...listParams.value,
          cursor: pageParam,
          per_page: pageSize.value,
        },
        signal,
      )
      if (!pageParam && hasUserSearch) {
        void queryClient.invalidateQueries({ queryKey: queryKeys.searchHistory() })
      }
      return result
    },
    initialPageParam: undefined as Record<string, unknown> | undefined,
    getNextPageParam: (lastPage) =>
      (lastPage.cursor as Record<string, unknown> | null | undefined) ?? undefined,
    staleTime: computed(() => (filters.value.order_by === 'random' ? Infinity : 30_000)),
    refetchOnWindowFocus: false,
    refetchOnReconnect: computed(() => filters.value.order_by !== 'random'),
  })

  const novels = computed<Novel[]>(
    () => query.data.value?.pages.flatMap((page) => page.novels || []) ?? [],
  )
  const hasExcluded = computed(() => query.data.value?.pages[0]?.has_excluded ?? false)
  const loading = computed(
    () => !queryEnabled.value || query.isPending.value || query.isFetchingNextPage.value,
  )
  const noMoreData = computed(() => query.status.value === 'success' && !query.hasNextPage.value)
  const error = computed(() =>
    query.error.value
      ? getApiErrorMessage(query.error.value, '加载失败，请检查网络或后端状态')
      : null,
  )

  const handleLoadMore = async () => {
    if (!query.hasNextPage.value || query.isFetchingNextPage.value || query.isPending.value) return
    await query.fetchNextPage()
  }

  const invalidateNovels = () => queryClient.invalidateQueries({ queryKey: queryKeys.novelsAll() })

  function matchesNovelCard(n: Novel, target: Novel): boolean {
    if (target.is_series && target.series_id != null) {
      return Boolean(n.is_series && n.series_id === target.series_id)
    }
    return !n.is_series && n.id === target.id
  }

  function patchNovelInCache(updated: Novel) {
    queryClient.setQueriesData<InfiniteData<NovelListResult>>(
      { queryKey: ['novels', 'list'] },
      (old) => {
        if (!old) return old
        return {
          ...old,
          pages: old.pages.map((page) => ({
            ...page,
            novels: page.novels.map((n) => (matchesNovelCard(n, updated) ? updated : n)),
          })),
        }
      },
    )
  }

  function patchNovelStateInCache(
    payload: {
      id: number
      field: 'is_favourite' | 'is_special_follow'
      value: boolean
      seriesId?: number | null
    },
    authorId?: number,
  ) {
    queryClient.setQueriesData<InfiniteData<NovelListResult>>(
      { queryKey: ['novels', 'list'] },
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

  function removeNovelFromCache(novelId: number, seriesId?: number | null) {
    queryClient.setQueriesData<InfiniteData<NovelListResult>>(
      { queryKey: ['novels', 'list'] },
      (old) => {
        if (!old) return old
        return {
          ...old,
          pages: old.pages.map((page) => ({
            ...page,
            novels: page.novels.filter((n) => {
              if (seriesId != null) {
                return !(n.is_series && n.series_id === seriesId)
              }
              return n.is_series || n.id !== novelId
            }),
          })),
        }
      },
    )
  }

  const handleSearch = (q?: string) => navigateSearch(q ?? filters.value.q)

  const resetFilters = () => navigateToSection('novels')

  return {
    novels,
    loading,
    error,
    noMoreData,
    filters,
    activeSection,
    hasExcluded,
    isSeriesDrilldown,
    handleSearch,
    handleHistorySelect: navigateHistoryItem,
    removeFilterChip,
    handleLoadMore,
    handleCardSearch: navigateCardSearch,
    toggleOnlyFavouriteTags,
    resetFilters,
    invalidateNovels,
    patchNovelInCache,
    patchNovelStateInCache,
    removeNovelFromCache,
  }
}

export type { NovelFilters }
