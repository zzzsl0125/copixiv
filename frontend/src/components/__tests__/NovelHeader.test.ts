import { beforeEach, describe, expect, it, vi } from 'vitest'
import { VueQueryPlugin, QueryClient } from '@tanstack/vue-query'
import { mount } from '@vue/test-utils'
import { nextTick } from 'vue'
import NovelHeader from '../features/NovelHeader.vue'
import type { NovelFilters } from '../../types'

vi.mock('../../api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api')>()
  return {
    ...actual,
    searchHistoryApi: {
      ...actual.searchHistoryApi,
      getSearchHistory: vi.fn().mockResolvedValue([]),
      deleteSearchHistoryItem: vi.fn().mockResolvedValue(undefined),
      clearSearchHistory: vi.fn().mockResolvedValue(undefined),
    },
  }
})

function makeFilters(overrides: Partial<NovelFilters> = {}): NovelFilters {
  return {
    tags: [],
    exclude_tags: [],
    q: '',
    order_by: 'random',
    order_direction: 'DESC',
    min_like: 500,
    min_text: 3000,
    ...overrides,
  }
}

function mountHeader(props: {
  filters: NovelFilters
  authorLabel?: string | null
  seriesLabel?: string | null
  hasFavouriteTags?: boolean
}) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })
  return mount(NovelHeader, {
    props,
    global: {
      plugins: [[VueQueryPlugin, { queryClient }]],
    },
  })
}

describe('NovelHeader unified tokenized search bar', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('keeps search box empty for pure sidebar views and shows scoped placeholder', () => {
    const wrapper = mountHeader({
      filters: makeFilters({ view: 'favourites' }),
    })

    expect(wrapper.findAll('[data-testid^="search-chip-"]')).toHaveLength(0)
    expect(wrapper.get('input[aria-label="搜索小说"]').attributes('placeholder')).toBe(
      '在「我的收藏」中搜索标题 / 作者 / 标签…',
    )
    expect(wrapper.find('[data-testid="search-clear-all"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('renders inline chips for narrowing filters with resolved names and never duplicates q', () => {
    const wrapper = mountHeader({
      filters: makeFilters({
        view: 'favourites',
        author_id: 42,
        series_id: 7,
        tags: ['百合', '短篇'],
        q: '星空',
      }),
      authorLabel: 'Alice',
      seriesLabel: 'MySeries',
    })

    const chips = wrapper.findAll('[data-testid^="search-chip-"]')
    const labels = chips.map((c) => c.text())
    expect(labels).toEqual([
      '我的收藏',
      '系列：MySeries',
      '作者：Alice',
      '标签：百合',
      '标签：短篇',
    ])
    expect(labels.some((l) => l.startsWith('搜索：'))).toBe(false)
    expect((wrapper.get('input[aria-label="搜索小说"]').element as HTMLInputElement).value).toBe(
      '星空',
    )
    expect(wrapper.find('[data-testid="search-clear-all"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('removes last chip on Backspace when input is empty and emits clear-all on clear button', async () => {
    const wrapper = mountHeader({
      filters: makeFilters({
        tags: ['百合', '短篇'],
        q: '',
      }),
    })

    const input = wrapper.get('input[aria-label="搜索小说"]')
    await input.trigger('keydown', { key: 'Backspace' })
    await nextTick()
    expect(wrapper.emitted('remove-chip')).toEqual([['tag', '短篇']])

    await wrapper.get('[data-testid="search-clear-all"]').trigger('click')
    expect(wrapper.emitted('clear-all')).toEqual([[]])
    wrapper.unmount()
  })

  it('never renders search-chip-source and keeps normal placeholder when source is active alone or combined', () => {
    // Pure source filter keeps default placeholder and renders no chips
    const sourceOnly = mountHeader({
      filters: makeFilters({ source: 'esj' }),
    })
    expect(sourceOnly.find('[data-testid="search-chip-source"]').exists()).toBe(false)
    expect(sourceOnly.findAll('[data-testid^="search-chip-"]')).toHaveLength(0)
    expect(sourceOnly.get('input[aria-label="搜索小说"]').attributes('placeholder')).toBe(
      '搜索标题 / 作者 / 系列 / 标签 / 作品链接或 ID…',
    )
    expect(sourceOnly.find('[data-testid="search-clear-all"]').exists()).toBe(false)
    sourceOnly.unmount()

    // Personal view + source keeps the personal view placeholder and renders no chips
    const viewAndSource = mountHeader({
      filters: makeFilters({ view: 'favourites', source: 'esj' }),
    })
    expect(viewAndSource.find('[data-testid="search-chip-source"]').exists()).toBe(false)
    expect(viewAndSource.findAll('[data-testid^="search-chip-"]')).toHaveLength(0)
    expect(viewAndSource.get('input[aria-label="搜索小说"]').attributes('placeholder')).toBe(
      '在「我的收藏」中搜索标题 / 作者 / 标签…',
    )
    viewAndSource.unmount()

    // Source combined with narrowing filters (tags + q) renders only narrowing chips, never source chip
    const combined = mountHeader({
      filters: makeFilters({
        source: 'esj',
        tags: ['百合'],
        q: '星空',
      }),
    })
    expect(combined.find('[data-testid="search-chip-source"]').exists()).toBe(false)
    expect(combined.findAll('[data-testid^="search-chip-"]').map((c) => c.text())).toEqual([
      '标签：百合',
    ])
    expect(combined.get('input[aria-label="搜索小说"]').attributes('placeholder')).toBe(
      '继续输入关键词筛选…',
    )
    combined.unmount()
  })

  it('renders exclude_tags and only_favourite_tags chips with distinct styles and removes them cleanly', async () => {
    const wrapper = mountHeader({
      filters: makeFilters({
        only_favourite_tags: true,
        tags: ['百合'],
        exclude_tags: ['NTR', 'BE'],
      }),
    })

    const favChip = wrapper.get('[data-testid="search-chip-only_favourite_tags"]')
    expect(favChip.text()).toBe('仅喜爱标签')
    expect(favChip.classes()).toContain('bg-indigo-50')

    const excludeChips = wrapper.findAll('[data-testid="search-chip-exclude_tag"]')
    expect(excludeChips.map((c) => c.text())).toEqual(['排除：NTR', '排除：BE'])
    expect(excludeChips[0]!.classes()).toContain('bg-rose-50')

    // Backspace removes the last chip (exclude_tag: BE)
    const input = wrapper.get('input[aria-label="搜索小说"]')
    await input.trigger('keydown', { key: 'Backspace' })
    await nextTick()
    expect(wrapper.emitted('remove-chip')?.[0]).toEqual(['exclude_tag', 'BE'])

    // Clicking remove button on only_favourite_tags chip emits remove-chip cleanly
    await favChip.get('button').trigger('click')
    expect(wrapper.emitted('remove-chip')?.[1]).toEqual(['only_favourite_tags', undefined])

    // Clicking remove button on exclude_tag chip emits remove-chip with tag value
    await excludeChips[0]!.get('button').trigger('click')
    expect(wrapper.emitted('remove-chip')?.[2]).toEqual(['exclude_tag', 'NTR'])

    wrapper.unmount()
  })

  it('renders and toggles 「仅看喜爱」 button based on hasFavouriteTags and active filter', async () => {
    const hidden = mountHeader({
      filters: makeFilters(),
      hasFavouriteTags: false,
    })
    expect(hidden.find('[data-testid="filter-only-fav-tags"]').exists()).toBe(false)
    hidden.unmount()

    const inactive = mountHeader({
      filters: makeFilters(),
      hasFavouriteTags: true,
    })
    const btn = inactive.get('[data-testid="filter-only-fav-tags"]')
    expect(btn.attributes('aria-pressed')).toBe('false')
    expect(btn.classes()).toContain('bg-white')
    await btn.trigger('click')
    expect(inactive.emitted('toggle-only-favourite-tags')).toHaveLength(1)
    inactive.unmount()

    const active = mountHeader({
      filters: makeFilters({ only_favourite_tags: true }),
      hasFavouriteTags: false,
    })
    const activeBtn = active.get('[data-testid="filter-only-fav-tags"]')
    expect(activeBtn.attributes('aria-pressed')).toBe('true')
    expect(activeBtn.classes()).toContain('bg-indigo-50')
    expect(activeBtn.classes()).toContain('text-indigo-700')
    active.unmount()
  })
})
