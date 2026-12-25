import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { Novel, TagPreference } from '../../types'

const mocks = vi.hoisted(() => ({
  downloadUrl: vi.fn(),
  replaceNovelContent: vi.fn(),
  unlockNovelBody: vi.fn(),
  deleteNovel: vi.fn(),
  deleteSeries: vi.fn(),
  searchAuthors: vi.fn().mockResolvedValue([]),
  searchSeries: vi.fn().mockResolvedValue([]),
  confirm: vi.fn().mockResolvedValue(true),
}))

vi.mock('../../lib/utils', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../lib/utils')>()
  return {
    ...actual,
    downloadUrl: mocks.downloadUrl,
  }
})

vi.mock('../../api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api')>()
  return {
    ...actual,
    novelApi: {
      ...actual.novelApi,
      replaceNovelContent: mocks.replaceNovelContent,
      unlockNovelBody: mocks.unlockNovelBody,
      deleteNovel: mocks.deleteNovel,
      deleteSeries: mocks.deleteSeries,
      searchAuthors: mocks.searchAuthors,
      searchSeries: mocks.searchSeries,
    },
  }
})

vi.mock('../../composables', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../composables')>()
  return {
    ...actual,
    useConfirm: () => ({ confirm: mocks.confirm }),
  }
})

import SeriesBar from '../features/SeriesBar.vue'
import EditNovelModal from '../features/EditNovelModal.vue'
import NovelCard from '../features/NovelCard.vue'

function makeNovel(overrides: Partial<Novel> = {}): Novel {
  return {
    id: 1001,
    title: '测试小说',
    author_id: 10,
    author_name: '测试作者',
    like: 10,
    view: 20,
    text: 5000,
    create_time: '2026-01-01T00:00:00+08:00',
    has_epub: false,
    file_missing: false,
    body_locked: false,
    tags: ['R-18'],
    is_favourite: false,
    is_special_follow: false,
    series_id: 99,
    series_name: '测试系列',
    series_index: 1,
    source: 'pixiv',
    external_url: null,
    can_sync: true,
    is_series: false,
    chapter_count: 1,
    editable_fields: ['series_index', 'tags', 'create_time'],
    ...overrides,
  }
}

describe('SeriesBar & EditNovelModal body replace', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('SeriesBar renders series label and triggers single merged download with default format', async () => {
    const wrapper = mount(SeriesBar, {
      props: {
        seriesId: 16220306,
        seriesLabel: '碧蓝航线！',
        defaultExportFormat: 'prefer_epub',
      },
    })

    expect(wrapper.text()).toContain('碧蓝航线！')
    await wrapper.get('[data-testid="series-bar-download"]').trigger('click')
    expect(mocks.downloadUrl).toHaveBeenCalledWith(
      '/api/novels/series/16220306/download?format=prefer_epub',
    )
  })

  it('EditNovelModal uploads replacement body and unlocks body_locked', async () => {
    const lockedNovel = makeNovel({ text: 32000, body_locked: true })
    const unlockedNovel = makeNovel({ text: 32000, body_locked: false })
    mocks.replaceNovelContent.mockResolvedValue(lockedNovel)
    mocks.unlockNovelBody.mockResolvedValue(unlockedNovel)

    const wrapper = mount(EditNovelModal, {
      props: {
        isOpen: true,
        novel: makeNovel(),
      },
      global: {
        stubs: { teleport: true },
      },
    })

    expect(wrapper.find('[data-testid="edit-body-locked-badge"]').exists()).toBe(false)

    const fileInput = wrapper.get('[data-testid="edit-replace-file-input"]')
    const file = new File(['full content'], 'full.txt', { type: 'text/plain' })
    Object.defineProperty(fileInput.element, 'files', { value: [file], configurable: true })
    await fileInput.trigger('change')
    await flushPromises()

    expect(mocks.replaceNovelContent).toHaveBeenCalledWith(1001, file)
    expect(wrapper.emitted('updated')?.[0]?.[0]).toEqual(lockedNovel)

    await wrapper.setProps({ novel: lockedNovel })
    expect(wrapper.find('[data-testid="edit-body-locked-badge"]').exists()).toBe(true)

    await wrapper.get('[data-testid="edit-unlock-body"]').trigger('click')
    await flushPromises()

    expect(mocks.unlockNovelBody).toHaveBeenCalledWith(1001)
    expect(wrapper.emitted('updated')?.[1]?.[0]).toEqual(unlockedNovel)
  })

  it('NovelCard shows 全文 badge only when body_locked is true', () => {
    const unlockedWrapper = mount(NovelCard, {
      props: {
        novel: makeNovel({ body_locked: false }),
        isActive: false,
      },
    })
    expect(unlockedWrapper.text()).not.toContain('全文')

    const lockedWrapper = mount(NovelCard, {
      props: {
        novel: makeNovel({ body_locked: true }),
        isActive: false,
      },
    })
    expect(lockedWrapper.text()).toContain('全文')
    const badge = lockedWrapper
      .findAll('span')
      .find((el) => el.text() === '全文')
    expect(badge?.attributes('title')).toBe('正文已替换为本地全本（已锁定，同步不覆盖）')
  })

  it('EditNovelModal disables all 6 fields based on editable_fields', () => {
    const readOnlyWrapper = mount(EditNovelModal, {
      props: {
        isOpen: true,
        novel: makeNovel({ editable_fields: [] }),
      },
      global: {
        stubs: { teleport: true },
      },
    })

    expect(readOnlyWrapper.get('[data-testid="edit-title"]').attributes('disabled')).toBeDefined()
    expect(readOnlyWrapper.get('[data-testid="edit-author-id"]').attributes('disabled')).toBeDefined()
    expect(readOnlyWrapper.get('[data-testid="edit-series-id"]').attributes('disabled')).toBeDefined()
    expect(readOnlyWrapper.get('[data-testid="edit-series-index"]').attributes('disabled')).toBeDefined()
    expect(readOnlyWrapper.get('[data-testid="edit-tag-input"]').attributes('disabled')).toBeDefined()
    expect(readOnlyWrapper.get('[data-testid="edit-tag-remove-R-18"]').attributes('disabled')).toBeDefined()
    expect(readOnlyWrapper.get('[data-testid="edit-date"]').attributes('disabled')).toBeDefined()
    expect(readOnlyWrapper.get('[data-testid="edit-source-badge"]').text()).toContain('Pixiv')

    const allEditableWrapper = mount(EditNovelModal, {
      props: {
        isOpen: true,
        novel: makeNovel({
          source: 'local',
          author_id: null,
          series_id: null,
          editable_fields: ['title', 'author_id', 'series_id', 'series_index', 'tags', 'create_time'],
        }),
      },
      global: {
        stubs: { teleport: true },
      },
    })

    expect(allEditableWrapper.get('[data-testid="edit-title"]').attributes('disabled')).toBeUndefined()
    expect(allEditableWrapper.get('[data-testid="edit-author-id"]').attributes('disabled')).toBeUndefined()
    expect(allEditableWrapper.get('[data-testid="edit-series-id"]').attributes('disabled')).toBeUndefined()
    expect(allEditableWrapper.get('[data-testid="edit-series-index"]').attributes('disabled')).toBeUndefined()
    expect(allEditableWrapper.get('[data-testid="edit-tag-input"]').attributes('disabled')).toBeUndefined()
    expect(allEditableWrapper.get('[data-testid="edit-tag-remove-R-18"]').attributes('disabled')).toBeUndefined()
    expect(allEditableWrapper.get('[data-testid="edit-date"]').attributes('disabled')).toBeUndefined()
    expect(allEditableWrapper.get('[data-testid="edit-source-badge"]').text()).toContain('本地')
  })

  it('EditNovelModal emits typed deleted payload for single novels and folded series', async () => {
    mocks.deleteNovel.mockResolvedValue(undefined)
    mocks.deleteSeries.mockResolvedValue(undefined)
    mocks.confirm.mockResolvedValue(true)

    const novelWrapper = mount(EditNovelModal, {
      props: { isOpen: true, novel: makeNovel({ id: 42, is_series: false, series_id: 99 }) },
      global: { stubs: { teleport: true } },
    })
    await novelWrapper.get('[data-testid="edit-delete"]').trigger('click')
    await flushPromises()
    expect(mocks.deleteNovel).toHaveBeenCalledWith(42)
    expect(novelWrapper.emitted('deleted')?.[0]?.[0]).toEqual({
      id: 42,
      isSeries: false,
      seriesId: null,
    })

    const seriesWrapper = mount(EditNovelModal, {
      props: { isOpen: true, novel: makeNovel({ id: 100, is_series: true, series_id: 77 }) },
      global: { stubs: { teleport: true } },
    })
    await seriesWrapper.get('[data-testid="edit-delete"]').trigger('click')
    await flushPromises()
    expect(mocks.deleteSeries).toHaveBeenCalledWith(77)
    expect(seriesWrapper.emitted('deleted')?.[0]?.[0]).toEqual({
      id: 100,
      isSeries: true,
      seriesId: 77,
    })
  })

  it('NovelCard sorts favourite tags by sort_index, normal tags in original order, and blocked tags last', () => {
    const prefs: TagPreference[] = [
      { id: 1, tag: 'NTR', preference: 'blocked', sort_index: 0, reference_count: 2 },
      { id: 2, tag: '奇幻', preference: 'favourite', sort_index: 2, reference_count: 10 },
      { id: 3, tag: '百合', preference: 'favourite', sort_index: 0, reference_count: 20 },
      { id: 4, tag: '短篇', preference: 'favourite', sort_index: 1, reference_count: 15 },
    ]
    const wrapper = mount(NovelCard, {
      props: {
        novel: makeNovel({
          tags: ['普通B', 'NTR', '奇幻', '普通A', '百合', '短篇'],
        }),
        isActive: false,
        tagPreferences: prefs,
      },
    })

    const tagEls = wrapper.findAll('[data-testid="novel-card-tag"]')
    expect(tagEls.map((el) => el.text())).toEqual(['百合', '短篇', '奇幻', '普通B', '普通A', 'NTR'])
    expect(tagEls[0]!.classes()).toContain('bg-blue-100')
    expect(tagEls[5]!.classes()).toContain('line-through')
    expect(tagEls[5]!.classes()).toContain('text-red-400')
    wrapper.unmount()
  })

  it('NovelCard supports left-click filter and right-click / Shift+click tag quick-action menu', async () => {
    const prefs: TagPreference[] = [
      { id: 1, tag: '百合', preference: 'favourite', sort_index: 0, reference_count: 20 },
      { id: 2, tag: 'NTR', preference: 'blocked', sort_index: 0, reference_count: 2 },
    ]
    const wrapper = mount(NovelCard, {
      props: {
        novel: makeNovel({ tags: ['百合', '日常', 'NTR'] }),
        isActive: false,
        tagPreferences: prefs,
      },
      global: {
        stubs: { teleport: true },
      },
    })

    const tags = wrapper.findAll('[data-testid="novel-card-tag"]')
    // Left-click filters immediately without opening menu
    await tags[0]!.trigger('click')
    expect(wrapper.emitted('search')).toEqual([['tag', '百合']])
    expect(wrapper.find('[data-testid="tag-context-menu"]').exists()).toBe(false)

    // Right-click on favourite tag shows 「取消喜爱标签」 and 「设为厌恶标签」
    await tags[0]!.trigger('contextmenu', { clientX: 120, clientY: 160 })
    await flushPromises()
    expect(wrapper.find('[data-testid="tag-context-menu"]').exists()).toBe(true)
    expect(wrapper.get('[data-testid="tag-menu-toggle-favourite"]').text()).toBe('取消喜爱标签')
    expect(wrapper.get('[data-testid="tag-menu-toggle-blocked"]').text()).toBe('设为厌恶标签')

    await wrapper.get('[data-testid="tag-menu-toggle-favourite"]').trigger('click')
    expect(wrapper.emitted('set-tag-preference')?.[0]).toEqual([{ tag: '百合', preference: null }])
    expect(wrapper.find('[data-testid="tag-context-menu"]').exists()).toBe(false)

    // Shift+click on normal tag opens menu and supports temporary exclude & find similar alias
    await tags[1]!.trigger('click', { shiftKey: true, clientX: 80, clientY: 90 })
    await flushPromises()
    expect(wrapper.find('[data-testid="tag-context-menu"]').exists()).toBe(true)
    expect(wrapper.get('[data-testid="tag-menu-toggle-favourite"]').text()).toBe('设为喜爱标签')
    await wrapper.get('[data-testid="tag-menu-exclude"]').trigger('click')
    expect(wrapper.emitted('exclude-tag')).toEqual([['日常']])

    await tags[1]!.trigger('contextmenu', { clientX: 80, clientY: 90 })
    await flushPromises()
    await wrapper.get('[data-testid="tag-menu-find-similar"]').trigger('click')
    expect(wrapper.emitted('find-similar-tag')).toEqual([['日常']])

    // Right-click on blocked tag shows 「取消厌恶标签」, Escape closes menu
    await tags[2]!.trigger('contextmenu', { clientX: 80, clientY: 90 })
    await flushPromises()
    expect(wrapper.get('[data-testid="tag-menu-toggle-blocked"]').text()).toBe('取消厌恶标签')
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }))
    await flushPromises()
    expect(wrapper.find('[data-testid="tag-context-menu"]').exists()).toBe(false)

    wrapper.unmount()
  })
})
