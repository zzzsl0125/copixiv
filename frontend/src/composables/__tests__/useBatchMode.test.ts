import { beforeEach, describe, expect, it, vi } from 'vitest'
import { defineComponent, h, nextTick, reactive, ref } from 'vue'
import { mount } from '@vue/test-utils'
import { QueryClient, VueQueryPlugin } from '@tanstack/vue-query'
import { DEFAULT_PAGE_SIZE } from '../../config'
import type { Novel, NovelFilters, SelectionKey } from '../../types'
import { flushPromises, mountWithQuery } from '../../test-utils/queryWrapper'

const apiMocks = vi.hoisted(() => ({
  countNovels: vi.fn(),
  getNovelIds: vi.fn(),
  matchNovelIds: vi.fn(),
  sortNovelIds: vi.fn(),
  getNovelsByIds: vi.fn(),
}))

const toastMocks = vi.hoisted(() => ({
  show: vi.fn(),
  success: vi.fn(),
  error: vi.fn(),
  info: vi.fn(),
  warning: vi.fn(),
}))

vi.mock('../../api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api')>()
  return {
    ...actual,
    novelApi: {
      ...actual.novelApi,
      countNovels: apiMocks.countNovels,
      getNovelIds: apiMocks.getNovelIds,
      matchNovelIds: apiMocks.matchNovelIds,
      sortNovelIds: apiMocks.sortNovelIds,
      getNovelsByIds: apiMocks.getNovelsByIds,
    },
  }
})

vi.mock('../useToast', () => ({
  useToast: () => toastMocks,
}))

import { useBatchMode } from '../useBatchMode'
import { useNovelShellState, useProvideNovelShellState } from '../useNovelShellState'

function makeNovel(id: number, overrides: Partial<Novel> = {}): Novel {
  return {
    id,
    title: `Novel ${id}`,
    author_id: 1,
    author_name: 'Author',
    series_id: null,
    series_name: null,
    series_index: null,
    like: 100,
    view: 200,
    text: 1000,
    has_epub: false,
    file_missing: false,
    body_locked: false,
    create_time: null,
    source: 'pixiv',
    can_sync: false,
    is_favourite: false,
    is_special_follow: false,
    is_series: false,
    chapter_count: 1,
    tags: [],
    editable_fields: [],
    ...overrides,
  }
}

function makeSeriesCard(seriesId: number, repId = seriesId * 100): Novel {
  return makeNovel(repId, {
    title: `Series ${seriesId}`,
    is_series: true,
    series_id: seriesId,
    series_name: `Series ${seriesId}`,
    chapter_count: 3,
  })
}

function makeFilters(overrides: Partial<NovelFilters> = {}): NovelFilters {
  return reactive<NovelFilters>({
    tags: [],
    exclude_tags: [],
    q: '',
    min_like: 0,
    min_text: 0,
    order_by: 'id',
    order_direction: 'DESC',
    ...overrides,
  })
}

const nk = (id: number): SelectionKey => ({ kind: 'novel', id })
const sk = (id: number): SelectionKey => ({ kind: 'series', id })

describe('useBatchMode (typed novel/series selection & selected collection view)', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.stubGlobal('scrollTo', vi.fn())
    apiMocks.countNovels.mockResolvedValue({ total: 12, truncated: false })
    apiMocks.getNovelIds.mockResolvedValue({ novel_ids: [2, 3], series_ids: [10], total: 3 })
    apiMocks.matchNovelIds.mockResolvedValue({
      matching_novel_ids: [1, 3],
      matching_series_ids: [10],
    })
    apiMocks.sortNovelIds.mockImplementation(
      async (scope: { novel_ids?: number[]; series_ids?: number[] }) => {
        const items: SelectionKey[] = [
          ...(scope.novel_ids ?? []).map(nk),
          ...(scope.series_ids ?? []).map(sk),
        ]
        return { items, total: items.length }
      },
    )
    apiMocks.getNovelsByIds.mockImplementation(async (req: { items?: SelectionKey[] }) => ({
      novels: (req.items ?? []).map((item) =>
        item.kind === 'series' ? makeSeriesCard(item.id) : makeNovel(item.id),
      ),
    }))
  })

  it('gates count query on batch mode and manages typed novel + series selection', async () => {
    const filters = makeFilters()

    const { result: batch, wrapper } = await mountWithQuery(() => useBatchMode(filters))
    expect(batch.isBatchMode.value).toBe(false)
    expect(batch.scope.value).toBeNull()
    expect(apiMocks.countNovels).not.toHaveBeenCalled()

    batch.enter()
    await nextTick()
    await flushPromises(5)

    expect(apiMocks.countNovels).toHaveBeenCalledWith(
      expect.objectContaining({
        min_like: 0,
        min_text: 0,
        exclude_blocked: undefined,
      }),
      expect.any(AbortSignal),
    )
    expect(batch.matchedCount.value).toBe(12)

    // Toggle standalone novel & folded series cards cleanly
    const n1 = makeNovel(1)
    const s10 = makeSeriesCard(10, 1) // note: rep.id collides with novel 1, typed keys keep them distinct!
    batch.toggleCard(n1)
    batch.toggleCard(s10)
    expect(batch.isCardSelected(n1)).toBe(true)
    expect(batch.isCardSelected(s10)).toBe(true)
    expect(batch.selectedCount.value).toBe(2)
    expect(batch.scope.value).toEqual({
      novel_ids: [1],
      series_ids: [10],
    })
    batch.removeCard(s10)
    expect(batch.selectedNovelIds.value).toEqual(new Set([1]))
    expect(batch.selectedSeriesIds.value).toEqual(new Set())

    // Unfiltered clear wipes all without hitting matchNovelIds
    const clearAllRes = await batch.clearSelectionInScope()
    expect(clearAllRes).toEqual({ removed: 1, remaining: 0 })
    expect(apiMocks.matchNovelIds).not.toHaveBeenCalled()

    // Accumulate picks across filter changes and union via selectAllMatched
    batch.toggleCard(n1)
    filters.q = 'fantasy'
    await nextTick()
    await flushPromises(5)

    const selectRes = await batch.selectAllMatched()
    expect(selectRes).toEqual({ added: 3, total: 3 })
    expect(batch.selectedNovelIds.value).toEqual(new Set([1, 2, 3]))
    expect(batch.selectedSeriesIds.value).toEqual(new Set([10]))

    // Filtered clear removes only matching novels [1, 3] and series [10], preserving novel 2
    const scopedRes = await batch.clearSelectionInScope()
    expect(apiMocks.matchNovelIds).toHaveBeenCalledWith(
      expect.objectContaining({
        novel_ids: [1, 2, 3],
        series_ids: [10],
        q: 'fantasy',
      }),
    )
    expect(scopedRes).toEqual({ removed: 3, remaining: 1 })
    expect(batch.selectedNovelIds.value).toEqual(new Set([2]))
    expect(batch.selectedSeriesIds.value.size).toBe(0)

    batch.exit()
    expect(batch.isBatchMode.value).toBe(false)
    expect(batch.selectedCount.value).toBe(0)
    expect(batch.scope.value).toBeNull()

    wrapper.unmount()
  })

  it('guards stale sortNovelIds responses with seq', async () => {
    let resolveFirstSort!: (val: { items: SelectionKey[]; total: number }) => void
    let resolveSecondSort!: (val: { items: SelectionKey[]; total: number }) => void

    apiMocks.sortNovelIds
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveFirstSort = resolve
          }),
      )
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveSecondSort = resolve
          }),
      )

    apiMocks.getNovelsByIds.mockResolvedValue({ novels: [makeNovel(2), makeNovel(1)] })

    const filters = ref<NovelFilters>({
      tags: [],
      exclude_tags: [],
      q: '',
      order_by: 'like',
      order_direction: 'DESC',
      min_like: 0,
      min_text: 0,
    })
    const afterLayout = vi.fn()

    const { result: batch, wrapper } = await mountWithQuery(() =>
      useBatchMode(filters, { afterLayout }),
    )
    batch.enter()
    batch.toggleCard(nk(1))
    batch.toggleCard(nk(2))
    await nextTick()

    const togglePromise = batch.toggleViewSelected()
    await nextTick()

    expect(batch.viewingSelected.value).toBe(true)
    expect(batch.viewLoading.value).toBe(true)

    filters.value = { ...filters.value, order_direction: 'ASC' }
    await nextTick()

    resolveSecondSort({ items: [nk(2), nk(1)], total: 2 })
    await flushPromises(5)

    resolveFirstSort({ items: [nk(1), nk(2)], total: 2 })
    await togglePromise
    await flushPromises(5)
    await nextTick()

    expect(apiMocks.getNovelsByIds).toHaveBeenCalledTimes(1)
    expect(apiMocks.getNovelsByIds).toHaveBeenCalledWith(
      { items: [nk(2), nk(1)] },
      expect.any(AbortSignal),
    )
    expect(batch.viewLoading.value).toBe(false)
    expect(batch.selectedNovels.value.map((n) => n.id)).toEqual([2, 1])
    expect(afterLayout).toHaveBeenCalled()

    wrapper.unmount()
  })

  it('paginates selected items by DEFAULT_PAGE_SIZE, loads more, and handles removal + exhaustion', async () => {
    const total = DEFAULT_PAGE_SIZE + 5
    const keys = Array.from({ length: total }, (_, i) => nk(i + 1))
    const filters = makeFilters({ order_by: 'random' })

    const { result: batch, wrapper } = await mountWithQuery(() => useBatchMode(filters))
    batch.enter()
    for (const k of keys) batch.toggleCard(k)
    await nextTick()

    await batch.toggleViewSelected()
    await flushPromises(5)
    expect(apiMocks.sortNovelIds).not.toHaveBeenCalled()
    expect(apiMocks.getNovelsByIds).toHaveBeenCalledTimes(1)
    expect(apiMocks.getNovelsByIds).toHaveBeenLastCalledWith(
      { items: keys.slice(0, DEFAULT_PAGE_SIZE) },
      expect.any(AbortSignal),
    )
    expect(batch.viewShownCount.value).toBe(DEFAULT_PAGE_SIZE)
    expect(batch.viewTotalCount.value).toBe(total)
    expect(batch.viewHasMore.value).toBe(true)

    apiMocks.getNovelsByIds.mockRejectedValueOnce(new Error('network timeout'))
    await batch.loadMoreSelected()
    await flushPromises(5)
    expect(toastMocks.error).toHaveBeenCalledWith('network timeout')
    expect(batch.viewLoadingMore.value).toBe(false)
    expect(batch.viewHasMore.value).toBe(true)

    await batch.loadMoreSelected()
    await flushPromises(5)
    expect(apiMocks.getNovelsByIds).toHaveBeenLastCalledWith(
      { items: keys.slice(DEFAULT_PAGE_SIZE) },
      expect.any(AbortSignal),
    )
    expect(batch.viewShownCount.value).toBe(total)
    expect(batch.viewHasMore.value).toBe(false)

    wrapper.unmount()
  })

  it('prunes stale selected keys dropped by sortNovelIds or getNovelsByIds and closes if none remain', async () => {
    const filters = makeFilters({ order_by: 'like', order_direction: 'DESC' })
    const { result: batch, wrapper } = await mountWithQuery(() => useBatchMode(filters))

    batch.enter()
    batch.toggleCard(nk(1))
    batch.toggleCard(nk(2))
    batch.toggleCard(sk(30))
    await nextTick()

    apiMocks.sortNovelIds.mockResolvedValueOnce({ items: [sk(30), nk(1)], total: 2 })
    await batch.toggleViewSelected()
    await flushPromises(5)

    expect(batch.selectedNovelIds.value).toEqual(new Set([1]))
    expect(batch.selectedSeriesIds.value).toEqual(new Set([30]))
    expect(batch.selectedCount.value).toBe(2)

    await batch.toggleViewSelected()
    filters.order_by = 'random'
    await nextTick()

    apiMocks.getNovelsByIds.mockResolvedValueOnce({ novels: [makeNovel(1)] })
    await batch.toggleViewSelected()
    await flushPromises(5)

    expect(batch.selectedNovelIds.value).toEqual(new Set([1]))
    expect(batch.selectedSeriesIds.value.size).toBe(0)

    await batch.toggleViewSelected()
    apiMocks.getNovelsByIds.mockResolvedValueOnce({ novels: [] })
    await batch.toggleViewSelected()
    await flushPromises(5)
    await nextTick()

    expect(batch.selectedCount.value).toBe(0)
    expect(batch.viewingSelected.value).toBe(false)

    wrapper.unmount()
  })

  it('patches novels/states in selected view and syncs shell.isInCollectionView', async () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false, gcTime: 0 } },
    })
    const filters = makeFilters({ order_by: 'like', order_direction: 'DESC' })

    let batch!: ReturnType<typeof useBatchMode>
    let shell!: ReturnType<typeof useNovelShellState>

    const Child = defineComponent({
      setup() {
        shell = useNovelShellState()
        batch = useBatchMode(filters)
        return () => h('div')
      },
    })
    const Parent = defineComponent({
      setup() {
        useProvideNovelShellState()
        return () => h(Child)
      },
    })

    const wrapper = mount(Parent, {
      global: { plugins: [[VueQueryPlugin, { queryClient }]] },
    })

    batch.enter()
    batch.toggleCard(nk(1))
    batch.toggleCard(nk(2))
    apiMocks.getNovelsByIds.mockResolvedValueOnce({
      novels: [
        makeNovel(1, { author_id: 10, title: 'Old 1' }),
        makeNovel(2, { author_id: 10, title: 'Old 2' }),
      ],
    })
    await batch.toggleViewSelected()
    await flushPromises(5)
    await nextTick()

    expect(shell.isInCollectionView.value).toBe(true)

    batch.patchSelectedNovel(makeNovel(1, { author_id: 10, title: 'New 1' }))
    batch.patchSelectedNovelState({ id: 1, field: 'is_favourite', value: true })
    batch.patchSelectedNovelState({ id: 1, field: 'is_special_follow', value: true }, 10)

    expect(batch.selectedNovels.value[0]).toMatchObject({
      title: 'New 1',
      is_favourite: true,
      is_special_follow: true,
    })
    expect(batch.selectedNovels.value[1]).toMatchObject({
      is_favourite: false,
      is_special_follow: true,
    })

    batch.exit()
    await nextTick()
    expect(shell.isInCollectionView.value).toBe(false)

    wrapper.unmount()
  })

  it('intersects clearSelectionInScope by scope when only source is set with min_like=0 and min_text=0', async () => {
    const filters = makeFilters({ source: 'esj', min_like: 0, min_text: 0 })
    const { result: batch, wrapper } = await mountWithQuery(() => useBatchMode(filters))

    batch.enter()
    batch.toggleCard(nk(1))
    batch.toggleCard(nk(2))
    batch.toggleCard(sk(10))
    await nextTick()

    expect(batch.hasFilter.value).toBe(true)

    apiMocks.matchNovelIds.mockResolvedValueOnce({
      matching_novel_ids: [1],
      matching_series_ids: [10],
    })

    const res = await batch.clearSelectionInScope()
    expect(apiMocks.matchNovelIds).toHaveBeenCalledWith(
      expect.objectContaining({
        source: 'esj',
        min_like: 0,
        min_text: 0,
        novel_ids: [1, 2],
        series_ids: [10],
      }),
    )
    expect(res).toEqual({ removed: 2, remaining: 1 })
    expect(batch.selectedNovelIds.value).toEqual(new Set([2]))
    expect(batch.selectedSeriesIds.value.size).toBe(0)

    wrapper.unmount()
  })

  it('forwards exclude_tags, only_favourite_tags, and personal shelf exclude_blocked=false in batch APIs', async () => {
    const filters = makeFilters({
      view: 'favourites',
      tags: ['百合'],
      exclude_tags: ['NTR'],
      only_favourite_tags: true,
    })
    const { result: batch, wrapper } = await mountWithQuery(() => useBatchMode(filters))

    batch.enter()
    await nextTick()
    await flushPromises(5)

    expect(apiMocks.countNovels).toHaveBeenCalledWith(
      expect.objectContaining({
        view: 'favourites',
        tags: ['百合'],
        exclude_tags: ['NTR'],
        only_favourite_tags: true,
        exclude_blocked: false,
      }),
      expect.any(AbortSignal),
    )

    await batch.selectAllMatched()
    expect(apiMocks.getNovelIds).toHaveBeenCalledWith(
      expect.objectContaining({
        view: 'favourites',
        tags: ['百合'],
        exclude_tags: ['NTR'],
        only_favourite_tags: true,
        exclude_blocked: false,
      }),
    )

    await batch.clearSelectionInScope()
    expect(apiMocks.matchNovelIds).toHaveBeenCalledWith(
      expect.objectContaining({
        view: 'favourites',
        tags: ['百合'],
        exclude_tags: ['NTR'],
        only_favourite_tags: true,
        exclude_blocked: false,
      }),
    )

    wrapper.unmount()
  })
})
