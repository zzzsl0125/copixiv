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
    sourceApi: {
      ...actual.sourceApi,
      list: vi.fn().mockResolvedValue([]),
    },
  }
})

function makeFilters(overrides: Partial<NovelFilters> = {}): NovelFilters {
  return {
    tags: [],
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
})
