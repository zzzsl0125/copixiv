import { beforeEach, describe, expect, it, vi } from 'vitest'
import { focusManager, onlineManager, QueryClient } from '@tanstack/vue-query'
import type { Novel, NovelListResult } from '../../types'
import type { SourceShelfDef } from '../../types/sources'
import { hasNarrowingFilters, SECTIONS, shouldBypassBlockedTags } from '../../config'
import { flushPromises, mountWithQuery } from '../../test-utils/queryWrapper'

const mocks = vi.hoisted(() => ({
  getNovels: vi.fn<() => Promise<NovelListResult>>(),
  listSources: vi.fn(),
  getSystemConfig: vi.fn(),
}))

vi.mock('../../api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api')>()
  return {
    ...actual,
    novelApi: {
      ...actual.novelApi,
      getNovels: mocks.getNovels,
    },
    sourceApi: {
      ...actual.sourceApi,
      list: mocks.listSources,
    },
    systemApi: {
      ...actual.systemApi,
      getConfig: mocks.getSystemConfig,
    },
  }
})

import {
  buildNovelQuery,
  computeSearchFilters,
  computeStructuredFilters,
  parseNovelQuery,
  useNovels,
} from '../index'
import { queryKeys } from '../../api'

function makeNovel(id: number, overrides: Partial<Novel> = {}): Novel {
  return {
    id,
    title: `Novel ${id}`,
    author_id: 100 + Math.abs(id),
    author_name: `Author ${id}`,
    series_id: null,
    series_name: null,
    series_index: null,
    like: 600,
    view: 1000,
    text: 4000,
    has_epub: false,
    file_missing: false,
    body_locked: false,
    create_time: null,
    source: 'pixiv',
    can_sync: true,
    external_url: `https://www.pixiv.net/novel/show.php?id=${id}`,
    is_favourite: false,
    is_special_follow: false,
    is_series: false,
    chapter_count: 1,
    tags: [],
    editable_fields: [],
    ...overrides,
  }
}

describe('useNovelQueryState & useNovels (v3 structured params)', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mocks.listSources.mockResolvedValue([])
    mocks.getSystemConfig.mockResolvedValue({
      default_min_like: 500,
      default_min_text: 3000,
      default_order_by: 'random',
      default_page_size: 30,
    })
  })

  it('canonicalizes structured route query parameters and ignores invalid enums', () => {
    expect(buildNovelQuery(computeStructuredFilters({}))).toEqual({})
    expect(buildNovelQuery(computeStructuredFilters({ view: 'favourites' }))).toEqual({
      view: 'favourites',
    })
    expect(
      buildNovelQuery({
        ...computeStructuredFilters({}),
        min_like: 0,
        order_by: 'like',
      }),
    ).toEqual({
      order_by: 'like',
      min_like: '0',
    })

    const parsedInvalid = parseNovelQuery({
      view: 'not_a_view',
      order_by: 'bogus_col',
      order_direction: 'SIDEWAYS',
      min_like: '-5',
    })
    expect(parsedInvalid).toEqual({
      tags: [],
      q: '',
      order_by: 'random',
      order_direction: 'DESC',
      min_like: 500,
      min_text: 3000,
    })

    // Free text with semicolons stays verbatim in `q` (never split into DSL)
    const semicolonQuery = parseNovelQuery({ q: 'Re:Zero; Starting Life' })
    expect(semicolonQuery.q).toBe('Re:Zero; Starting Life')
    expect(buildNovelQuery(semicolonQuery)).toEqual({ q: 'Re:Zero; Starting Life' })

    // Repeated tags preserve deduplicated order
    const multiTags = parseNovelQuery({ tags: ['百合', '短篇', '百合'] })
    expect(multiTags.tags).toEqual(['百合', '短篇'])
    expect(buildNovelQuery(multiTags)).toEqual({ tags: ['百合', '短篇'] })

    // Custom BrowseDefaults override discovery defaults without altering shelf/search 0/0 semantics
    const customBrowse = {
      min_like: 1000,
      min_text: 8000,
      order_by: 'like' as const,
      page_size: 50,
    }
    expect(computeStructuredFilters({}, [], customBrowse)).toEqual({
      tags: [],
      q: '',
      order_by: 'like',
      order_direction: 'DESC',
      min_like: 1000,
      min_text: 8000,
    })
    expect(buildNovelQuery(computeStructuredFilters({}, [], customBrowse), [], customBrowse)).toEqual(
      {},
    )
    expect(computeStructuredFilters({ view: 'favourites' }, [], customBrowse)).toEqual({
      view: 'favourites',
      tags: [],
      q: '',
      order_by: SECTIONS.favourites.order_by,
      order_direction: SECTIONS.favourites.order_direction,
      min_like: 0,
      min_text: 0,
    })
  })

  it('computes ordering and blocked-tag bypass across shelves, drilldowns, and free search', () => {
    expect(computeStructuredFilters({ source: 'local' })).toMatchObject({
      source: 'local',
      order_by: 'create_time',
      order_direction: 'DESC',
      min_like: 0,
      min_text: 0,
    })
    expect(computeStructuredFilters({ source: 'esj', q: 'fantasy' })).toMatchObject({
      source: 'esj',
      q: 'fantasy',
      order_by: 'like',
      order_direction: 'DESC',
      min_like: 0,
      min_text: 0,
    })
    expect(computeStructuredFilters({ series_id: 42 })).toMatchObject({
      series_id: 42,
      order_by: 'id',
      order_direction: 'ASC',
      min_like: 0,
      min_text: 0,
    })
    expect(computeStructuredFilters({ author_id: 99 })).toMatchObject({
      author_id: 99,
      order_by: 'create_time',
      order_direction: 'DESC',
      min_like: 0,
      min_text: 0,
    })
    expect(computeSearchFilters('1234567')).toMatchObject({
      q: '1234567',
      order_by: 'create_time',
      order_direction: 'DESC',
    })
    expect(computeSearchFilters('sci-fi')).toMatchObject({
      q: 'sci-fi',
      order_by: 'like',
      order_direction: 'DESC',
      min_like: 0,
      min_text: 0,
    })

    const customShelf: SourceShelfDef = {
      section_id: 'custom',
      label: 'Custom',
      source: 'custom',
      min_like: 100,
      min_text: 500,
      order_by: 'create_time',
      order_direction: 'ASC',
      icon: 'book',
      intake_action: 'none',
      intake_placeholder: '',
      intake_button_text: '',
    }
    expect(computeStructuredFilters({ source: 'custom' }, [customShelf])).toEqual({
      source: 'custom',
      tags: [],
      q: '',
      order_by: 'create_time',
      order_direction: 'ASC',
      min_like: 100,
      min_text: 500,
    })

    expect(shouldBypassBlockedTags(computeStructuredFilters({}))).toBeUndefined()
    expect(shouldBypassBlockedTags(computeStructuredFilters({ view: 'favourites' }))).toBe(false)
    expect(shouldBypassBlockedTags(computeStructuredFilters({ source: 'esj' }))).toBe(false)
    expect(shouldBypassBlockedTags(computeStructuredFilters({ source: 'esj', q: 'fantasy' }))).toBeUndefined()
  })

  it('keeps order_by=random staleTime=Infinity and never refetches on focus or reconnect', async () => {
    mocks.getNovels
      .mockResolvedValueOnce({
        novels: [makeNovel(1)],
        cursor: { seed: 'abc', h: 'def' },
        has_excluded: false,
      })
      .mockResolvedValueOnce({
        novels: [makeNovel(2)],
        cursor: null,
        has_excluded: false,
      })

    const invalidateSpy = vi.spyOn(QueryClient.prototype, 'invalidateQueries')
    const { result, queryClient, wrapper } = await mountWithQuery(() => useNovels())
    await flushPromises()

    expect(mocks.getNovels).toHaveBeenCalledTimes(1)
    expect(mocks.getNovels).toHaveBeenCalledWith(
      expect.objectContaining({
        q: undefined,
        exclude_blocked: undefined,
      }),
      expect.any(AbortSignal),
    )
    expect(invalidateSpy).not.toHaveBeenCalledWith({ queryKey: queryKeys.searchHistory() })
    invalidateSpy.mockRestore()
    expect(result.novels.value.map((n) => n.id)).toEqual([1])
    expect(result.noMoreData.value).toBe(false)

    const queries = queryClient.getQueryCache().findAll({ queryKey: ['novels', 'list'] })
    expect(queries).toHaveLength(1)
    const obsOpts = queries[0]!.observers[0]!.options
    expect(obsOpts.staleTime).toBe(Infinity)
    expect(obsOpts.refetchOnWindowFocus).toBe(false)
    expect(obsOpts.refetchOnReconnect).toBe(false)

    focusManager.setFocused(false)
    focusManager.setFocused(true)
    onlineManager.setOnline(false)
    onlineManager.setOnline(true)
    await flushPromises()
    expect(mocks.getNovels).toHaveBeenCalledTimes(1)

    await result.handleLoadMore()
    await flushPromises()
    expect(mocks.getNovels).toHaveBeenCalledTimes(2)
    expect(result.novels.value.map((n) => n.id)).toEqual([1, 2])
    expect(result.noMoreData.value).toBe(true)

    result.patchNovelInCache(makeNovel(1, { title: 'Updated One' }))
    result.patchNovelStateInCache({ id: 2, field: 'is_favourite', value: true })
    expect(result.novels.value[0]?.title).toBe('Updated One')
    expect(result.novels.value[1]?.is_favourite).toBe(true)

    result.removeNovelFromCache(1)
    expect(result.novels.value.map((n) => n.id)).toEqual([2])
    expect(mocks.getNovels).toHaveBeenCalledTimes(2)

    wrapper.unmount()
  })

  it('sends structured q and source shelf params cleanly', async () => {
    const invalidateSpy = vi.spyOn(QueryClient.prototype, 'invalidateQueries')
    mocks.getNovels.mockResolvedValue({
      novels: [makeNovel(5)],
      cursor: null,
      has_excluded: false,
    })

    const searchMount = await mountWithQuery(() => useNovels(), {
      initialRoute: '/?q=fantasy',
    })
    await flushPromises()

    expect(mocks.getNovels).toHaveBeenCalledWith(
      expect.objectContaining({
        q: 'fantasy',
        order_by: 'like',
        order_direction: 'DESC',
        min_like: 0,
        min_text: 0,
        exclude_blocked: undefined,
      }),
      expect.any(AbortSignal),
    )
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: queryKeys.searchHistory() })
    invalidateSpy.mockRestore()
    searchMount.wrapper.unmount()

    vi.clearAllMocks()
    mocks.listSources.mockResolvedValue([])
    mocks.getNovels.mockResolvedValue({
      novels: [makeNovel(1, { source: 'esj' })],
      cursor: null,
      has_excluded: false,
    })

    const shelfMount = await mountWithQuery(() => useNovels(), {
      initialRoute: '/?source=esj',
    })
    await flushPromises()

    expect(mocks.getNovels).toHaveBeenCalledWith(
      expect.objectContaining({
        source: 'esj',
        order_by: 'create_time',
        order_direction: 'DESC',
        min_like: 0,
        min_text: 0,
        exclude_blocked: false,
      }),
      expect.any(AbortSignal),
    )
    shelfMount.wrapper.unmount()
  })

  it('passes only_blocked=true when onlyBlocked option is enabled', async () => {
    mocks.getNovels.mockResolvedValueOnce({
      novels: [makeNovel(10)],
      cursor: null,
      has_excluded: false,
    })

    const { result, wrapper } = await mountWithQuery(() => useNovels({ onlyBlocked: true }))
    await flushPromises()

    expect(mocks.getNovels).toHaveBeenCalledWith(
      expect.objectContaining({
        only_blocked: true,
        exclude_blocked: undefined,
      }),
      expect.any(AbortSignal),
    )
    expect(result.novels.value.map((n) => n.id)).toEqual([10])

    wrapper.unmount()
  })

  it('waits for systemConfig on cold start to avoid double-fetching default browse', async () => {
    let resolveCfg!: (v: unknown) => void
    mocks.getSystemConfig.mockImplementationOnce(
      () => new Promise((resolve) => { resolveCfg = resolve }),
    )
    mocks.getNovels.mockResolvedValue({
      novels: [makeNovel(7)],
      cursor: null,
      has_excluded: false,
    })

    const { result, wrapper } = await mountWithQuery(() => useNovels())
    await flushPromises()

    // While systemConfig is pending, default browse has not fired yet
    expect(mocks.getNovels).not.toHaveBeenCalled()
    expect(result.loading.value).toBe(true)

    // Once systemConfig resolves with custom defaults, a single fetch fires with them
    resolveCfg({
      default_min_like: 1000,
      default_min_text: 8000,
      default_order_by: 'like',
      default_page_size: 50,
    })
    await flushPromises(5)

    expect(mocks.getNovels).toHaveBeenCalledTimes(1)
    expect(mocks.getNovels).toHaveBeenCalledWith(
      expect.objectContaining({
        min_like: 1000,
        min_text: 8000,
        order_by: 'like',
        per_page: 50,
      }),
      expect.any(AbortSignal),
    )

    wrapper.unmount()
  })

  it('hasNarrowingFilters detects only narrowing filter fields', () => {
    const empty = { tags: [], q: '' }
    expect(hasNarrowingFilters(empty)).toBe(false)
    expect(hasNarrowingFilters({ ...empty, q: '   ' })).toBe(false)
    expect(hasNarrowingFilters({ ...empty, q: 'alice' })).toBe(true)
    expect(hasNarrowingFilters({ ...empty, tags: ['百合'] })).toBe(true)
    expect(hasNarrowingFilters({ ...empty, series_id: 7 })).toBe(true)
    expect(hasNarrowingFilters({ ...empty, author_id: 42 })).toBe(true)
    expect(hasNarrowingFilters({ ...empty, source_key: '12345' })).toBe(true)
    expect(hasNarrowingFilters({ ...empty, has_epub: false })).toBe(true)
  })
})
