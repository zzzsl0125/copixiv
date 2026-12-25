import { QueryClient, VueQueryPlugin } from '@tanstack/vue-query'
import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'
import type { Novel, NovelListResult, TagPreference } from '../../types'

const mocks = vi.hoisted(() => ({
  getNovels: vi.fn<() => Promise<NovelListResult>>(),
  getTagPreferences: vi.fn<() => Promise<TagPreference[]>>(),
  setTagPreference: vi.fn(),
  updateTagPreference: vi.fn(),
  deleteTagPreference: vi.fn(),
  suggestTagAliases: vi.fn(),
  listSources: vi.fn(),
  getSystemConfig: vi.fn(),
  toastSuccess: vi.fn(),
  toastError: vi.fn(),
  toastInfo: vi.fn(),
}))

vi.mock('../../api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api')>()
  return {
    ...actual,
    novelApi: {
      ...actual.novelApi,
      getNovels: mocks.getNovels,
    },
    tagPreferenceApi: {
      ...actual.tagPreferenceApi,
      getTagPreferences: mocks.getTagPreferences,
      setTagPreference: mocks.setTagPreference,
      updateTagPreference: mocks.updateTagPreference,
      deleteTagPreference: mocks.deleteTagPreference,
    },
    tagAliasApi: {
      ...actual.tagAliasApi,
      suggestTagAliases: mocks.suggestTagAliases,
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

vi.mock('../../composables', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../composables')>()
  return {
    ...actual,
    useToast: () => ({
      show: vi.fn(),
      success: mocks.toastSuccess,
      error: mocks.toastError,
      info: mocks.toastInfo,
      warning: vi.fn(),
    }),
  }
})

import Novels from '../../views/Novels.vue'
import NovelCard from '../features/NovelCard.vue'
import NovelModalsHost from '../features/NovelModalsHost.vue'
import AliasSuggestModal from '../features/AliasSuggestModal.vue'

function makeNovel(id: number, overrides: Partial<Novel> = {}): Novel {
  return {
    id,
    title: `Novel ${id}`,
    author_id: 10,
    author_name: 'Author',
    series_id: null,
    series_name: null,
    series_index: null,
    like: 600,
    view: 1000,
    text: 5000,
    has_epub: false,
    file_missing: false,
    body_locked: false,
    create_time: '2026-01-01T00:00:00+08:00',
    source: 'esj',
    can_sync: false,
    external_url: null,
    is_favourite: false,
    is_special_follow: false,
    is_series: false,
    chapter_count: 1,
    tags: ['日常', '百合'],
    editable_fields: ['tags'],
    ...overrides,
  }
}

async function mountNovels(initialUrl: string, tagPrefs: TagPreference[] = []) {
  mocks.getTagPreferences.mockResolvedValue(tagPrefs)
  mocks.listSources.mockResolvedValue([])
  mocks.getSystemConfig.mockResolvedValue({
    default_min_like: 500,
    default_min_text: 3000,
    default_order_by: 'random',
    default_page_size: 30,
  })
  mocks.suggestTagAliases.mockResolvedValue({ items: [], next_cursor: null })

  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/', component: { template: '<div />' } }],
  })
  await router.push(initialUrl)
  await router.isReady()

  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })

  const wrapper = mount(Novels, {
    global: {
      plugins: [router, [VueQueryPlugin, { queryClient }]],
      stubs: {
        teleport: true,
        NovelModalsHost: true,
        AliasSuggestModal: true,
      },
    },
  })

  await flushPromises()
  return { wrapper, router, queryClient }
}

describe('Novels view tag integration & state sync', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.stubGlobal('scrollTo', vi.fn())
  })

  it('shows ExclusionBar for source-only browse and resets viewingExcluded on any filterKey change', async () => {
    mocks.getNovels.mockResolvedValue({
      novels: [makeNovel(1)],
      cursor: null,
      has_excluded: true,
    })

    const { wrapper, router } = await mountNovels('/?source=esj')

    const bar = wrapper.find('[data-testid="exclusion-bar"]')
    expect(bar.exists()).toBe(true)

    // Enter viewingExcluded mode
    await bar.get('button').trigger('click')
    await flushPromises()
    expect(mocks.getNovels).toHaveBeenLastCalledWith(
      expect.objectContaining({ source: 'esj', only_blocked: true }),
      expect.any(AbortSignal),
    )

    // Changing filterKey (e.g. navigating to another query) resets viewingExcluded=false
    await router.push('/?q=fantasy')
    await flushPromises()
    expect(mocks.getNovels).toHaveBeenLastCalledWith(
      expect.objectContaining({ q: 'fantasy', only_blocked: undefined }),
      expect.any(AbortSignal),
    )

    wrapper.unmount()
  })

  it('wires NovelCard quick actions: exclude-tag, set-tag-preference (create/update/delete), and find-similar-tag', async () => {
    const initialPrefs: TagPreference[] = [
      { id: 10, tag: '百合', preference: 'favourite', sort_index: 0, reference_count: 5 },
    ]
    mocks.getNovels.mockResolvedValue({
      novels: [makeNovel(1, { tags: ['日常', '百合'] })],
      cursor: null,
      has_excluded: false,
    })
    mocks.setTagPreference.mockResolvedValue({
      id: 11,
      tag: '日常',
      preference: 'blocked',
      sort_index: 0,
      reference_count: 1,
    })
    mocks.updateTagPreference.mockResolvedValue({
      id: 10,
      tag: '百合',
      preference: 'blocked',
      sort_index: 0,
      reference_count: 5,
    })
    mocks.deleteTagPreference.mockResolvedValue(undefined)

    const { wrapper, router } = await mountNovels('/?tags=百合', initialPrefs)
    const card = wrapper.findComponent(NovelCard)
    expect(card.exists()).toBe(true)

    // 1. exclude-tag moves tag from tags to exclude_tags
    wrapper.findComponent(NovelCard).vm.$emit('exclude-tag', '百合')
    await flushPromises()
    expect(router.currentRoute.value.query).toEqual({ exclude_tags: ['百合'] })

    // 2. set-tag-preference: create new preference for 「日常」
    wrapper.findComponent(NovelCard).vm.$emit('set-tag-preference', { tag: '日常', preference: 'blocked' })
    await flushPromises()
    expect(mocks.setTagPreference).toHaveBeenCalledWith('日常', 'blocked')
    expect(mocks.toastSuccess).toHaveBeenCalledWith('已将「日常」设为厌恶标签')

    // 3. set-tag-preference: update existing 「百合」 from favourite to blocked
    wrapper.findComponent(NovelCard).vm.$emit('set-tag-preference', { tag: '百合', preference: 'blocked' })
    await flushPromises()
    expect(mocks.updateTagPreference).toHaveBeenCalledWith(10, 'blocked')

    // 4. set-tag-preference: delete existing 「百合」
    wrapper.findComponent(NovelCard).vm.$emit('set-tag-preference', { tag: '百合', preference: null })
    await flushPromises()
    expect(mocks.deleteTagPreference).toHaveBeenCalledWith(10)

    // 5. find-similar-tag opens AliasSuggestModal with targetTag
    wrapper.findComponent(NovelCard).vm.$emit('find-similar-tag', '日常')
    await flushPromises()
    const modal = wrapper.findComponent(AliasSuggestModal)
    expect(modal.props('isOpen')).toBe(true)
    expect(modal.props('targetTag')).toBe('日常')

    wrapper.unmount()
  })

  it('invalidates novels query when edited novel tags change under active tag/blocked filtering', async () => {
    const novel = makeNovel(5, { tags: ['百合'] })
    mocks.getNovels.mockResolvedValue({
      novels: [novel],
      cursor: null,
      has_excluded: false,
    })

    const { wrapper } = await mountNovels('/?tags=百合')
    const initialCalls = mocks.getNovels.mock.calls.length

    // Open editingNovel via card edit event, then emit novel-updated with changed tags
    wrapper.findComponent(NovelCard).vm.$emit('edit', novel)
    await flushPromises()
    wrapper
      .findComponent(NovelModalsHost)
      .vm.$emit('novel-updated', { ...novel, tags: ['奇幻'] })
    await flushPromises()

    expect(mocks.getNovels.mock.calls.length).toBeGreaterThan(initialCalls)
    wrapper.unmount()
  })

  it('toggles only_favourite_tags from NovelHeader button and forwards it to getNovels', async () => {
    const favPrefs: TagPreference[] = [
      { id: 10, tag: '百合', preference: 'favourite', sort_index: 0, reference_count: 5 },
    ]
    mocks.getNovels.mockResolvedValue({
      novels: [makeNovel(1, { tags: ['百合'] })],
      cursor: null,
      has_excluded: false,
    })

    const { wrapper, router } = await mountNovels('/', favPrefs)
    const btn = wrapper.get('[data-testid="filter-only-fav-tags"]')
    expect(btn.attributes('aria-pressed')).toBe('false')

    await btn.trigger('click')
    await flushPromises()

    expect(router.currentRoute.value.query).toEqual({ only_favourite_tags: 'true' })
    expect(btn.attributes('aria-pressed')).toBe('true')
    expect(mocks.getNovels).toHaveBeenLastCalledWith(
      expect.objectContaining({ only_favourite_tags: true }),
      expect.any(AbortSignal),
    )

    wrapper.unmount()
  })
})
