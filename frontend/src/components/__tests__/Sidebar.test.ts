import { QueryClient, VueQueryPlugin } from '@tanstack/vue-query'
import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'
import type { SourceItem, SourceShelfDef } from '../../types'

const mocks = vi.hoisted(() => ({
  listSources: vi.fn<() => Promise<SourceItem[]>>(),
  getSystemConfig: vi.fn(),
}))

vi.mock('../../api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api')>()
  return {
    ...actual,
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

import Sidebar from '../Sidebar.vue'

function makeShelf(source: string, label: string, overrides: Partial<SourceShelfDef> = {}): SourceShelfDef {
  return {
    section_id: `shelf_${source}`,
    source,
    label,
    icon: 'book-marked',
    min_like: 0,
    min_text: 0,
    order_by: 'create_time',
    order_direction: 'DESC',
    intake_action: 'none',
    intake_button_text: '',
    intake_placeholder: '',
    ...overrides,
  }
}

function makeSource(
  source: string,
  overrides: {
    enabled?: boolean
    display_name?: string
    badge_label?: string
    shelf?: SourceShelfDef | null
  } = {},
): SourceItem {
  return {
    source,
    enabled: overrides.enabled ?? true,
    config: {},
    credential_count: 0,
    valid_credential_count: 0,
    manifest: {
      source,
      display_name: overrides.display_name ?? source.toUpperCase(),
      badge_label: overrides.badge_label ?? '',
      badge_class: '',
      allow_proxy_config: true,
      enabled_by_default: true,
      capabilities: [],
      editable_fields: [],
      credential_kinds: [],
      shelf: overrides.shelf ?? null,
    },
  }
}

async function mountSidebar(
  initialUrl = '/',
  sources: SourceItem[] = [],
) {
  mocks.listSources.mockResolvedValue(sources)
  mocks.getSystemConfig.mockResolvedValue({
    default_min_like: 500,
    default_min_text: 3000,
    default_order_by: 'random',
    default_page_size: 30,
  })

  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/', component: { template: '<div />' } },
      { path: '/sources', component: { template: '<div />' } },
      { path: '/tasks', component: { template: '<div />' } },
      { path: '/tag-management', component: { template: '<div />' } },
      { path: '/settings', component: { template: '<div />' } },
      { path: '/failed-novels', component: { template: '<div />' } },
    ],
  })

  await router.push(initialUrl)
  await router.isReady()

  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })

  const wrapper = mount(Sidebar, {
    props: { isOpen: true },
    global: {
      plugins: [router, [VueQueryPlugin, { queryClient }]],
    },
  })

  await flushPromises()
  return { wrapper, router, queryClient }
}

const THREE_SOURCES: SourceItem[] = [
  makeSource('pixiv', {
    display_name: 'Pixiv',
    badge_label: '',
    shelf: null,
  }),
  makeSource('esj', {
    display_name: 'ESJZone',
    badge_label: 'ESJ',
    shelf: makeShelf('esj', 'ESJ书架'),
  }),
  makeSource('local', {
    display_name: '本地上传',
    badge_label: '本地',
    shelf: null,
  }),
  makeSource('disabled_src', {
    enabled: false,
    display_name: '停用书源',
    badge_label: '停用',
    shelf: makeShelf('disabled_src', '停用书架'),
  }),
]

describe('Sidebar', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('expands 「阅览」, 「配置」, and 「其他」 by default and allows collapsing them', async () => {
    const { wrapper } = await mountSidebar('/', THREE_SOURCES)

    const browseToggle = wrapper.get('[data-testid="nav-group-browse-toggle"]')
    const configToggle = wrapper.get('[data-testid="nav-group-config-toggle"]')
    const otherToggle = wrapper.get('[data-testid="nav-group-other-toggle"]')

    expect(browseToggle.attributes('aria-expanded')).toBe('true')
    expect(configToggle.attributes('aria-expanded')).toBe('true')
    expect(otherToggle.attributes('aria-expanded')).toBe('true')

    expect(wrapper.find('[data-testid="nav-sources"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="nav-settings"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="nav-batch-mode"]').exists()).toBe(true)

    await configToggle.trigger('click')
    await otherToggle.trigger('click')

    expect(configToggle.attributes('aria-expanded')).toBe('false')
    expect(otherToggle.attributes('aria-expanded')).toBe('false')
    expect(wrapper.find('[data-testid="nav-sources"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="nav-settings"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="nav-batch-mode"]').exists()).toBe(false)

    wrapper.unmount()
  })

  it('never renders a 「书架」 nav group or nav-shelf-* items even when enabled sources define shelves', async () => {
    const { wrapper } = await mountSidebar('/', THREE_SOURCES)

    expect(wrapper.find('[data-testid="nav-group-shelves-toggle"]').exists()).toBe(false)
    expect(wrapper.findAll('[data-testid^="nav-shelf-"]')).toHaveLength(0)
    expect(wrapper.get('nav').text()).not.toContain('书架')

    expect(wrapper.find('[data-testid="nav-novels"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="nav-favourites"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="nav-special-follow"]').exists()).toBe(true)

    wrapper.unmount()
  })

  it('renders flattened 4 parameter rows without 「排序」 or 「筛选」 h3 section headings', async () => {
    const { wrapper } = await mountSidebar('/', THREE_SOURCES)

    expect(wrapper.findAll('h3')).toHaveLength(0)
    expect(wrapper.text()).toContain('排序方式')
    expect(wrapper.text()).toContain('最低点赞')
    expect(wrapper.text()).toContain('最低字数')
    expect(wrapper.text()).toContain('书源')

    expect(wrapper.find('[data-testid="sort-direction-toggle"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="filter-min-like"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="filter-min-text"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="filter-source"]').exists()).toBe(true)

    const resetBtn = wrapper.get('[data-testid="filter-reset-btn"]')
    expect(resetBtn.text()).toContain('重置排序与筛选')
    expect(resetBtn.attributes('title')).toBe('恢复当前视图的默认排序与筛选')

    wrapper.unmount()
  })

  it('hides the 「书源」 row when fewer than 2 enabled sources exist', async () => {
    const { wrapper: emptyWrapper } = await mountSidebar('/', [])
    expect(emptyWrapper.find('[data-testid="filter-source"]').exists()).toBe(false)
    emptyWrapper.unmount()

    const { wrapper: singleEnabledWrapper } = await mountSidebar('/', [
      makeSource('pixiv', { display_name: 'Pixiv', enabled: true }),
      makeSource('esj', { display_name: 'ESJZone', enabled: false }),
    ])
    expect(singleEnabledWrapper.find('[data-testid="filter-source"]').exists()).toBe(false)
    singleEnabledWrapper.unmount()
  })

  it('renders 「全部」 plus enabled sources with label fallback and display_name titles when >= 2 enabled sources exist', async () => {
    const { wrapper } = await mountSidebar('/', THREE_SOURCES)

    const allBtn = wrapper.get('[data-testid="filter-source-all"]')
    expect(allBtn.text()).toBe('全部')
    expect(allBtn.attributes('title')).toBe('全部书源')
    expect(allBtn.attributes('aria-checked')).toBe('true')

    const pixivBtn = wrapper.get('[data-testid="filter-source-pixiv"]')
    expect(pixivBtn.text()).toBe('Pixiv')
    expect(pixivBtn.attributes('title')).toBe('Pixiv')

    const esjBtn = wrapper.get('[data-testid="filter-source-esj"]')
    expect(esjBtn.text()).toBe('ESJ书架')
    expect(esjBtn.attributes('title')).toBe('ESJZone')

    const localBtn = wrapper.get('[data-testid="filter-source-local"]')
    expect(localBtn.text()).toBe('本地')
    expect(localBtn.attributes('title')).toBe('本地上传')

    expect(wrapper.find('[data-testid="filter-source-disabled_src"]').exists()).toBe(false)

    wrapper.unmount()
  })

  it('sets and clears source orthogonally while preserving existing view, tags, min_like, min_text, and sort', async () => {
    const { wrapper, router } = await mountSidebar(
      '/?view=favourites&tags=百合&min_like=500&min_text=3000&order_by=create_time',
      THREE_SOURCES,
    )

    await wrapper.get('[data-testid="filter-source-esj"]').trigger('click')
    await flushPromises()

    expect(router.currentRoute.value.query).toEqual({
      view: 'favourites',
      source: 'esj',
      tags: ['百合'],
      order_by: 'create_time',
      min_like: '500',
      min_text: '3000',
    })
    expect(wrapper.get('[data-testid="filter-source-esj"]').attributes('aria-checked')).toBe('true')

    await wrapper.get('[data-testid="filter-source-all"]').trigger('click')
    await flushPromises()

    expect(router.currentRoute.value.query).toEqual({
      view: 'favourites',
      tags: ['百合'],
      order_by: 'create_time',
      min_like: '500',
      min_text: '3000',
    })
    expect(wrapper.get('[data-testid="filter-source-all"]').attributes('aria-checked')).toBe('true')

    wrapper.unmount()

    // Pure personal view keeps its active nav highlight when filtered by source
    const { wrapper: favWrapper } = await mountSidebar('/?view=favourites', THREE_SOURCES)
    expect(favWrapper.get('[data-testid="nav-favourites"]').classes()).toContain('bg-gray-100')

    await favWrapper.get('[data-testid="filter-source-esj"]').trigger('click')
    await flushPromises()

    expect(favWrapper.get('[data-testid="nav-favourites"]').classes()).toContain('bg-gray-100')
    favWrapper.unmount()
  })

  it('disables 「重置排序与筛选」 at defaults and enables it when any of sort, direction, min_like, min_text, or source is customized', async () => {
    const { wrapper, router } = await mountSidebar('/', THREE_SOURCES)
    const isDisabled = () =>
      (wrapper.get('[data-testid="filter-reset-btn"]').element as HTMLButtonElement).disabled

    expect(isDisabled()).toBe(true)

    // 1. Customize sort order_by
    await wrapper.get('[data-testid="sort-by-like"]').trigger('click')
    await flushPromises()
    expect(isDisabled()).toBe(false)

    // Toggle sort direction (ASC) while on like sort
    await wrapper.get('[data-testid="sort-direction-toggle"]').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.query.order_direction).toBe('ASC')
    expect(isDisabled()).toBe(false)

    await wrapper.get('[data-testid="filter-reset-btn"]').trigger('click')
    await flushPromises()
    expect(isDisabled()).toBe(true)
    expect(router.currentRoute.value.query).toEqual({})

    // 2. Customize min_like
    await wrapper.get('[data-testid="filter-min-like-opt-2500"]').trigger('click')
    await flushPromises()
    expect(isDisabled()).toBe(false)

    await wrapper.get('[data-testid="filter-reset-btn"]').trigger('click')
    await flushPromises()
    expect(isDisabled()).toBe(true)

    // 3. Customize min_text
    await wrapper.get('[data-testid="filter-min-text-opt-10000"]').trigger('click')
    await flushPromises()
    expect(isDisabled()).toBe(false)

    await wrapper.get('[data-testid="filter-reset-btn"]').trigger('click')
    await flushPromises()
    expect(isDisabled()).toBe(true)

    // 4. Customize source
    await wrapper.get('[data-testid="filter-source-esj"]').trigger('click')
    await flushPromises()
    expect(isDisabled()).toBe(false)

    await wrapper.get('[data-testid="filter-reset-btn"]').trigger('click')
    await flushPromises()
    expect(isDisabled()).toBe(true)
    expect(router.currentRoute.value.query).toEqual({})

    wrapper.unmount()
  })

  it('resets ONLY sort, min_like, min_text, and source while preserving view, tags, and q', async () => {
    const { wrapper, router } = await mountSidebar(
      '/?view=favourites&tags=百合&tags=短篇&q=星空&source=esj&order_by=create_time&order_direction=ASC&min_like=1000&min_text=10000',
      THREE_SOURCES,
    )

    const resetBtn = wrapper.get('[data-testid="filter-reset-btn"]')
    expect((resetBtn.element as HTMLButtonElement).disabled).toBe(false)

    await resetBtn.trigger('click')
    await flushPromises()

    expect(router.currentRoute.value.query).toEqual({
      view: 'favourites',
      tags: ['百合', '短篇'],
      q: '星空',
    })
    expect((resetBtn.element as HTMLButtonElement).disabled).toBe(true)
    expect(wrapper.get('[data-testid="filter-source-all"]').attributes('aria-checked')).toBe('true')

    wrapper.unmount()
  })

  it('does not render sort/filter controls or bottom reset button on non-novels routes', async () => {
    const { wrapper } = await mountSidebar('/settings', THREE_SOURCES)

    expect(wrapper.find('[data-testid="sort-direction-toggle"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="filter-min-like"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="filter-min-text"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="filter-source"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="filter-reset-btn"]').exists()).toBe(false)

    wrapper.unmount()
  })

  it('does not render 「喜爱标签」 section and preserves only_favourite_tags on sidebar reset', async () => {
    const { wrapper, router } = await mountSidebar('/?only_favourite_tags=true', THREE_SOURCES)

    expect(wrapper.find('[data-testid="sidebar-fav-tags-section"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="filter-only-fav-tags"]').exists()).toBe(false)
    // Narrowing chip filter should not falsely enable sidebar reset button
    expect((wrapper.get('[data-testid="filter-reset-btn"]').element as HTMLButtonElement).disabled).toBe(true)

    // Sidebar reset preserves only_favourite_tags while clearing source
    await wrapper.get('[data-testid="filter-source-esj"]').trigger('click')
    await flushPromises()
    expect((wrapper.get('[data-testid="filter-reset-btn"]').element as HTMLButtonElement).disabled).toBe(false)
    await wrapper.get('[data-testid="filter-reset-btn"]').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.query).toEqual({ only_favourite_tags: 'true' })

    wrapper.unmount()
  })
})
