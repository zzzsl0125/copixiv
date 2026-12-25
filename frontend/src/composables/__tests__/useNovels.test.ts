import { beforeEach, describe, expect, it, vi } from 'vitest'
import { focusManager, onlineManager, QueryClient } from '@tanstack/vue-query'
import type { Novel, NovelListResult } from '../../types'
import {
  activeSectionFor,
  hasActiveStructuredQuery,
  hasNarrowingFilters,
  SECTIONS,
  shouldBypassBlockedTags,
} from '../../config'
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
  useNovelQueryState,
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
      exclude_tags: [],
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

    // Repeated tags & exclude_tags preserve deduplicated order, and only_favourite_tags normalizes to true/undefined
    const multiTags = parseNovelQuery({
      tags: ['百合', '短篇', '百合'],
      exclude_tags: ['NTR', 'BE', 'NTR'],
      only_favourite_tags: 'true',
    })
    expect(multiTags.tags).toEqual(['百合', '短篇'])
    expect(multiTags.exclude_tags).toEqual(['NTR', 'BE'])
    expect(multiTags.only_favourite_tags).toBe(true)
    expect(buildNovelQuery(multiTags)).toEqual({
      tags: ['百合', '短篇'],
      exclude_tags: ['NTR', 'BE'],
      only_favourite_tags: 'true',
    })
    const falseFav = parseNovelQuery({ only_favourite_tags: 'false' })
    expect(falseFav.only_favourite_tags).toBeUndefined()
    expect(buildNovelQuery(falseFav)).toEqual({})

    // Custom BrowseDefaults override discovery defaults (including orthogonal source-only browse)
    // without altering personal view / search 0/0 semantics
    const customBrowse = {
      min_like: 1000,
      min_text: 8000,
      order_by: 'like' as const,
      page_size: 50,
    }
    expect(computeStructuredFilters({}, customBrowse)).toEqual({
      tags: [],
      exclude_tags: [],
      q: '',
      order_by: 'like',
      order_direction: 'DESC',
      min_like: 1000,
      min_text: 8000,
    })
    expect(computeStructuredFilters({ source: 'esj' }, customBrowse)).toEqual({
      source: 'esj',
      tags: [],
      exclude_tags: [],
      q: '',
      order_by: 'like',
      order_direction: 'DESC',
      min_like: 1000,
      min_text: 8000,
    })
    expect(buildNovelQuery(computeStructuredFilters({}, customBrowse), customBrowse)).toEqual({})
    expect(
      buildNovelQuery(computeStructuredFilters({ source: 'esj' }, customBrowse), customBrowse),
    ).toEqual({ source: 'esj' })
    expect(computeStructuredFilters({ view: 'favourites' }, customBrowse)).toEqual({
      view: 'favourites',
      tags: [],
      exclude_tags: [],
      q: '',
      order_by: SECTIONS.favourites.order_by,
      order_direction: SECTIONS.favourites.order_direction,
      min_like: 0,
      min_text: 0,
    })
    expect(computeStructuredFilters({ view: 'favourites', source: 'esj' }, customBrowse)).toEqual({
      view: 'favourites',
      source: 'esj',
      tags: [],
      exclude_tags: [],
      q: '',
      order_by: SECTIONS.favourites.order_by,
      order_direction: SECTIONS.favourites.order_direction,
      min_like: 0,
      min_text: 0,
    })
  })

  it('computes ordering, activeSectionFor, and blocked-tag bypass with orthogonal source semantics', () => {
    // Pure source filter inherits browse defaults (orthogonal to view/narrowing)
    expect(computeStructuredFilters({ source: 'local' })).toMatchObject({
      source: 'local',
      order_by: 'random',
      order_direction: 'DESC',
      min_like: 500,
      min_text: 3000,
    })
    expect(computeStructuredFilters({ view: 'favourites', source: 'esj' })).toMatchObject({
      view: 'favourites',
      source: 'esj',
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

    // hasActiveStructuredQuery ignores source so source-only waits for systemConfig
    expect(hasActiveStructuredQuery(computeStructuredFilters({}))).toBe(false)
    expect(hasActiveStructuredQuery(computeStructuredFilters({ source: 'esj' }))).toBe(false)
    expect(hasActiveStructuredQuery(computeStructuredFilters({ view: 'favourites' }))).toBe(true)
    expect(hasActiveStructuredQuery(computeStructuredFilters({ source: 'esj', q: 'fantasy' }))).toBe(
      true,
    )

    // activeSectionFor ignores source so nav highlight stays intact
    expect(activeSectionFor(computeStructuredFilters({}))).toBe('novels')
    expect(activeSectionFor(computeStructuredFilters({ source: 'esj' }))).toBe('novels')
    expect(activeSectionFor(computeStructuredFilters({ view: 'favourites' }))).toBe('favourites')
    expect(activeSectionFor(computeStructuredFilters({ view: 'favourites', source: 'esj' }))).toBe(
      'favourites',
    )
    expect(
      activeSectionFor(computeStructuredFilters({ view: 'special_follow', source: 'pixiv' })),
    ).toBe('special_follow')
    expect(activeSectionFor(computeStructuredFilters({ source: 'esj', tags: ['百合'] }))).toBeNull()
    expect(
      activeSectionFor(computeStructuredFilters({ view: 'favourites', source: 'esj', q: 'abc' })),
    ).toBeNull()

    // Personal shelves (favourites / special_follow) ALWAYS bypass blocked tags even with narrowing filters;
    // browse, pure source, and non-shelf searches return undefined so backend applies system setting
    expect(shouldBypassBlockedTags(computeStructuredFilters({}))).toBeUndefined()
    expect(shouldBypassBlockedTags(computeStructuredFilters({ source: 'esj' }))).toBeUndefined()
    expect(shouldBypassBlockedTags(computeStructuredFilters({ view: 'favourites' }))).toBe(false)
    expect(
      shouldBypassBlockedTags(computeStructuredFilters({ view: 'favourites', source: 'esj' })),
    ).toBe(false)
    expect(
      shouldBypassBlockedTags(
        computeStructuredFilters({ view: 'special_follow', source: 'pixiv' }),
      ),
    ).toBe(false)
    expect(
      shouldBypassBlockedTags(computeStructuredFilters({ source: 'esj', q: 'fantasy' })),
    ).toBeUndefined()
    expect(
      shouldBypassBlockedTags(
        computeStructuredFilters({ view: 'favourites', source: 'esj', q: 'fantasy' }),
      ),
    ).toBe(false)
    expect(
      shouldBypassBlockedTags(
        computeStructuredFilters({ view: 'favourites', tags: ['百合'] }),
      ),
    ).toBe(false)
    expect(
      shouldBypassBlockedTags(
        computeStructuredFilters({ view: 'special_follow', exclude_tags: ['NTR'], only_favourite_tags: true }),
      ),
    ).toBe(false)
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

  it('sends structured q and orthogonal source filter params cleanly', async () => {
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
    mocks.getSystemConfig.mockResolvedValue({
      default_min_like: 500,
      default_min_text: 3000,
      default_order_by: 'random',
      default_page_size: 30,
    })
    mocks.getNovels.mockResolvedValue({
      novels: [makeNovel(1, { source: 'esj' })],
      cursor: null,
      has_excluded: false,
    })

    const sourceMount = await mountWithQuery(() => useNovels(), {
      initialRoute: '/?source=esj',
    })
    await flushPromises()

    expect(mocks.getNovels).toHaveBeenCalledWith(
      expect.objectContaining({
        source: 'esj',
        order_by: 'random',
        order_direction: 'DESC',
        min_like: 500,
        min_text: 3000,
        exclude_blocked: undefined,
      }),
      expect.any(AbortSignal),
    )
    sourceMount.wrapper.unmount()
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
    const empty = { tags: [], exclude_tags: [], q: '' }
    expect(hasNarrowingFilters(empty)).toBe(false)
    expect(hasNarrowingFilters({ ...empty, q: '   ' })).toBe(false)
    expect(hasNarrowingFilters({ ...empty, q: 'alice' })).toBe(true)
    expect(hasNarrowingFilters({ ...empty, tags: ['百合'] })).toBe(true)
    expect(hasNarrowingFilters({ ...empty, exclude_tags: ['NTR'] })).toBe(true)
    expect(hasNarrowingFilters({ ...empty, only_favourite_tags: true })).toBe(true)
    expect(hasNarrowingFilters({ ...empty, series_id: 7 })).toBe(true)
    expect(hasNarrowingFilters({ ...empty, author_id: 42 })).toBe(true)
    expect(hasNarrowingFilters({ ...empty, source_key: '12345' })).toBe(true)
    expect(hasNarrowingFilters({ ...empty, has_epub: false })).toBe(true)
  })

  it('tracks hasCustomSidebarFilters and resets only sidebar controls in resetSidebarFilters', async () => {
    const { result, router, wrapper } = await mountWithQuery(() => useNovelQueryState(), {
      initialRoute: '/',
    })
    await flushPromises()

    // Default browse has no custom sidebar filters
    expect(result.hasCustomSidebarFilters.value).toBe(false)
    expect(result.activeSection.value).toBe('novels')

    // Setting source alone marks sidebar filters custom while keeping activeSection = 'novels'
    await result.updateFilters({ source: 'esj' })
    await flushPromises()
    expect(result.filters.value.source).toBe('esj')
    expect(result.hasCustomSidebarFilters.value).toBe(true)
    expect(result.activeSection.value).toBe('novels')

    // Customizing sort / thresholds marks custom even after clearing source
    await result.updateFilters({ source: undefined, min_like: 0, order_by: 'like' })
    await flushPromises()
    expect(result.filters.value.source).toBeUndefined()
    expect(result.hasCustomSidebarFilters.value).toBe(true)

    // Reset restores browse defaults
    await result.resetSidebarFilters()
    await flushPromises()
    expect(router.currentRoute.value.query).toEqual({})
    expect(result.hasCustomSidebarFilters.value).toBe(false)

    // Scope preservation: view + narrowing filters + source + custom sort/thresholds
    await router.push({
      path: '/',
      query: {
        view: 'favourites',
        tags: ['百合', '短篇'],
        q: '星空',
        author_id: '42',
        series_id: '7',
        source_key: 'ext-1',
        has_epub: 'true',
        source: 'esj',
        order_by: 'create_time',
        order_direction: 'ASC',
        min_like: '500',
        min_text: '3000',
      },
    })
    await flushPromises()
    expect(result.hasCustomSidebarFilters.value).toBe(true)

    await result.resetSidebarFilters()
    await flushPromises()
    expect(result.filters.value).toEqual({
      view: 'favourites',
      tags: ['百合', '短篇'],
      exclude_tags: [],
      q: '星空',
      author_id: 42,
      series_id: 7,
      source_key: 'ext-1',
      has_epub: true,
      order_by: 'create_time',
      order_direction: 'DESC',
      min_like: 0,
      min_text: 0,
    })
    expect(result.filters.value.source).toBeUndefined()
    expect(result.hasCustomSidebarFilters.value).toBe(false)

    // Pure personal view with source & min_like resets back to pure personal view
    await router.push({
      path: '/',
      query: { view: 'favourites', source: 'pixiv', min_like: '100' },
    })
    await flushPromises()
    expect(result.activeSection.value).toBe('favourites')
    expect(result.hasCustomSidebarFilters.value).toBe(true)

    await result.resetSidebarFilters()
    await flushPromises()
    expect(router.currentRoute.value.query).toEqual({ view: 'favourites' })
    expect(result.hasCustomSidebarFilters.value).toBe(false)
    expect(result.activeSection.value).toBe('favourites')

    wrapper.unmount()
  })

  it('preserves orthogonal source across search, tag click, non-source chip removal, and updateFilters', async () => {
    const { result, wrapper } = await mountWithQuery(() => useNovelQueryState(), {
      initialRoute: '/?source=esj',
    })
    await flushPromises()

    await result.updateFilters({ min_like: 100 })
    await flushPromises()
    expect(result.filters.value).toMatchObject({ source: 'esj', min_like: 100 })

    await result.navigateSearch('fantasy')
    await flushPromises()
    expect(result.filters.value).toMatchObject({ source: 'esj', q: 'fantasy' })

    await result.navigateCardSearch('tag', '百合')
    await flushPromises()
    expect(result.filters.value).toMatchObject({ source: 'esj', q: 'fantasy', tags: ['百合'] })

    await result.removeFilterChip('tag', '百合')
    await flushPromises()
    expect(result.filters.value).toMatchObject({ source: 'esj', q: 'fantasy', tags: [] })

    await result.removeFilterChip('q')
    await flushPromises()
    expect(result.filters.value).toMatchObject({ source: 'esj', q: '' })

    wrapper.unmount()
  })

  it('toggles tag / exclude_tag mutually exclusively, handles only_favourite_tags, and passes params to useNovels', async () => {
    const { result, router, wrapper } = await mountWithQuery(() => useNovelQueryState(), {
      initialRoute: '/',
    })
    await flushPromises()

    await result.navigateCardSearch('tag', '百合')
    await flushPromises()
    expect(result.filters.value).toMatchObject({ tags: ['百合'], exclude_tags: [] })
    expect(result.hasCustomSidebarFilters.value).toBe(false)

    // Excluding a currently-included tag moves it out of tags into exclude_tags
    await result.navigateCardSearch('exclude_tag', '百合')
    await flushPromises()
    expect(result.filters.value).toMatchObject({ tags: [], exclude_tags: ['百合'] })
    expect(result.hasCustomSidebarFilters.value).toBe(false)

    // Including it again moves it out of exclude_tags back into tags
    await result.navigateCardSearch('tag', '百合')
    await flushPromises()
    expect(result.filters.value).toMatchObject({ tags: ['百合'], exclude_tags: [] })

    // Toggle only_favourite_tags on and remove via chip
    await result.toggleOnlyFavouriteTags()
    await flushPromises()
    expect(result.filters.value.only_favourite_tags).toBe(true)
    expect(router.currentRoute.value.query).toEqual({
      tags: ['百合'],
      only_favourite_tags: 'true',
    })
    expect(result.hasCustomSidebarFilters.value).toBe(false)

    await result.navigateCardSearch('exclude_tag', 'NTR')
    await flushPromises()
    expect(result.filters.value).toMatchObject({
      tags: ['百合'],
      exclude_tags: ['NTR'],
      only_favourite_tags: true,
    })

    // Sidebar reset preserves exclude_tags and only_favourite_tags while clearing source/min_like
    await result.updateFilters({ source: 'esj', min_like: 500 })
    await flushPromises()
    expect(result.hasCustomSidebarFilters.value).toBe(true)
    await result.resetSidebarFilters()
    await flushPromises()
    expect(result.filters.value).toMatchObject({
      tags: ['百合'],
      exclude_tags: ['NTR'],
      only_favourite_tags: true,
    })
    expect(result.filters.value.source).toBeUndefined()
    expect(result.hasCustomSidebarFilters.value).toBe(false)

    await result.removeFilterChip('exclude_tag', 'NTR')
    await result.removeFilterChip('only_favourite_tags')
    await flushPromises()
    expect(result.filters.value.exclude_tags).toEqual([])
    expect(result.filters.value.only_favourite_tags).toBeUndefined()
    wrapper.unmount()

    // Verify useNovels forwards exclude_tags, only_favourite_tags, and personal shelf exclude_blocked=false
    mocks.getNovels.mockResolvedValue({
      novels: [makeNovel(99)],
      cursor: null,
      has_excluded: false,
    })
    const novelsMount = await mountWithQuery(() => useNovels(), {
      initialRoute: '/?view=favourites&tags=百合&exclude_tags=NTR&only_favourite_tags=true',
    })
    await flushPromises()
    expect(mocks.getNovels).toHaveBeenCalledWith(
      expect.objectContaining({
        view: 'favourites',
        tags: ['百合'],
        exclude_tags: ['NTR'],
        only_favourite_tags: true,
        exclude_blocked: false,
      }),
      expect.any(AbortSignal),
    )
    novelsMount.wrapper.unmount()
  })

  it('waits for systemConfig on cold start for source-only browse routes', async () => {
    let resolveCfg!: (v: unknown) => void
    mocks.getSystemConfig.mockImplementationOnce(
      () => new Promise((resolve) => { resolveCfg = resolve }),
    )
    mocks.getNovels.mockResolvedValue({
      novels: [makeNovel(8, { source: 'esj' })],
      cursor: null,
      has_excluded: false,
    })

    const { result, wrapper } = await mountWithQuery(() => useNovels(), {
      initialRoute: '/?source=esj',
    })
    await flushPromises()

    expect(mocks.getNovels).not.toHaveBeenCalled()
    expect(result.loading.value).toBe(true)

    resolveCfg({
      default_min_like: 1000,
      default_min_text: 8000,
      default_order_by: 'like',
      default_page_size: 40,
    })
    await flushPromises(5)

    expect(mocks.getNovels).toHaveBeenCalledTimes(1)
    expect(mocks.getNovels).toHaveBeenCalledWith(
      expect.objectContaining({
        source: 'esj',
        min_like: 1000,
        min_text: 8000,
        order_by: 'like',
        per_page: 40,
        exclude_blocked: undefined,
      }),
      expect.any(AbortSignal),
    )

    wrapper.unmount()
  })
})
