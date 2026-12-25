import { defineComponent, h, nextTick } from 'vue'
import { QueryClient, VueQueryPlugin } from '@tanstack/vue-query'
import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const mocks = vi.hoisted(() => ({
  routerPush: vi.fn(),
  getTagPreferences: vi.fn(),
  setTagPreference: vi.fn(),
  updateTagPreference: vi.fn(),
  deleteTagPreference: vi.fn(),
  getTagAliases: vi.fn(),
  replaceTagAliasGroup: vi.fn(),
  deleteTagAliasGroup: vi.fn(),
  listTags: vi.fn(),
  toastError: vi.fn(),
  toastWarning: vi.fn(),
  toastSuccess: vi.fn(),
  confirm: vi.fn().mockResolvedValue(true),
}))

vi.mock('vue-router', async (importOriginal) => {
  const actual = await importOriginal<typeof import('vue-router')>()
  return {
    ...actual,
    useRouter: () => ({ push: mocks.routerPush }),
  }
})

vi.mock('../../api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api')>()
  return {
    ...actual,
    tagsApi: {
      ...actual.tagsApi,
      listTags: mocks.listTags,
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
      getTagAliases: mocks.getTagAliases,
      replaceTagAliasGroup: mocks.replaceTagAliasGroup,
      deleteTagAliasGroup: mocks.deleteTagAliasGroup,
    },
  }
})

vi.mock('../../composables', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../composables')>()
  return {
    ...actual,
    useToast: () => ({
      error: mocks.toastError,
      warning: mocks.toastWarning,
      success: mocks.toastSuccess,
      info: vi.fn(),
    }),
    useConfirm: () => ({ confirm: mocks.confirm }),
    useSystem: () => ({
      systemConfig: { value: { exclude_blocked_tag_novels: true } },
      updateConfig: vi.fn(),
      isUpdatingConfig: { value: false },
    }),
  }
})

import TagManagement from '../../views/TagManagement.vue'

function makeQueryClient() {
  return new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })
}

const AliasSuggestStub = defineComponent({
  name: 'AliasSuggestModal',
  props: { isOpen: Boolean, targetTag: String },
  emits: ['close', 'updated'],
  setup(props) {
    return () =>
      props.isOpen
        ? h('div', { 'data-testid': 'alias-suggest-stub', 'data-target': props.targetTag ?? '' })
        : null
  },
})

const BaseModalStub = defineComponent({
  name: 'BaseModal',
  props: { isOpen: Boolean, title: String },
  emits: ['close', 'confirm'],
  setup(props, { slots, emit }) {
    return () =>
      props.isOpen
        ? h('div', { 'data-testid': 'base-modal-stub' }, [
            slots.default?.(),
            h(
              'button',
              { type: 'button', 'data-testid': 'modal-confirm', onClick: () => emit('confirm') },
              '确认',
            ),
          ])
        : null
  },
})

describe('TagManagement', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mocks.getTagPreferences.mockResolvedValue([
      { id: 1, tag: 'sci-fi', preference: 'favourite', sort_index: 0, reference_count: 15 },
      { id: 2, tag: 'fantasy', preference: 'favourite', sort_index: 1, reference_count: 42 },
      { id: 3, tag: 'ntr', preference: 'blocked', sort_index: 2, reference_count: 7 },
    ])
    mocks.getTagAliases.mockResolvedValue([
      { id: 10, source: 'sf', target: 'sci-fi' },
      { id: 11, source: '科幻', target: 'sci-fi' },
    ])
    mocks.listTags.mockResolvedValue({
      items: [{ name: 'sci-fi', reference_count: 15, preference: 'favourite', alias_count: 2 }],
      total: 1,
    })
  })

  function mountView() {
    return mount(TagManagement, {
      global: {
        plugins: [[VueQueryPlugin, { queryClient: makeQueryClient() }]],
        stubs: {
          PageHeader: true,
          AliasSuggestModal: AliasSuggestStub,
          BaseModal: BaseModalStub,
        },
      },
    })
  }

  it('displays reference_count badges, filters live, navigates on tag click, switches preference, and opens AliasSuggestModal for targetTag', async () => {
    mocks.updateTagPreference.mockResolvedValueOnce({
      id: 1,
      tag: 'sci-fi',
      preference: 'blocked',
      sort_index: 0,
      reference_count: 15,
    })

    const wrapper = mountView()
    await flushPromises()

    const badges = wrapper.findAll('[data-testid="tag-ref-count"]').map((el) => el.text().trim())
    expect(badges).toEqual(['15', '42'])

    // Click tag name -> navigates to /?tags=sci-fi
    const firstTagLink = wrapper.findAll('[data-testid="tag-name-link"]')[0]!
    await firstTagLink.trigger('click')
    expect(mocks.routerPush).toHaveBeenCalledWith({ path: '/', query: { tags: ['sci-fi'] } })

    // Filter live
    const search = wrapper.get('[data-testid="tag-management-search"]')
    await search.setValue('fan')
    await nextTick()
    expect(wrapper.findAll('[data-testid="tag-name-link"]')).toHaveLength(1)
    expect(wrapper.get('[data-testid="tag-name-link"]').text()).toBe('fantasy')

    // Click 找相似 -> opens AliasSuggestModal with targetTag="fantasy"
    await wrapper.get('[data-testid="find-similar-btn"]').trigger('click')
    await nextTick()
    expect(wrapper.get('[data-testid="alias-suggest-stub"]').attributes('data-target')).toBe('fantasy')

    // Clear search and toggle sci-fi preference to blocked
    await search.setValue('')
    await nextTick()
    await wrapper.findAll('[data-testid="toggle-pref-btn"]')[0]!.trigger('click')
    await flushPromises()
    expect(mocks.updateTagPreference).toHaveBeenCalledWith(1, 'blocked')

    wrapper.unmount()
  })

  it('filters alias groups by target or source, shows target counts, and shows rename helper text in edit modal', async () => {
    const wrapper = mountView()
    await flushPromises()

    const aliasTab = wrapper.findAll('button').find((b) => b.text().includes('标签别名映射'))!
    await aliasTab.trigger('mousedown', { button: 0 })
    await aliasTab.trigger('click')
    await flushPromises()
    await nextTick()

    expect(wrapper.get('[data-testid="alias-target-count"]').text().trim()).toBe('15')

    // Search by source name '科幻' still matches the 'sci-fi' group
    const search = wrapper.get('[data-testid="tag-management-search"]')
    await search.setValue('科幻')
    await nextTick()
    expect(wrapper.findAll('[data-testid="alias-target-link"]')).toHaveLength(1)

    // Open Edit modal -> shows rename helper text
    const editBtn = wrapper.findAll('button').find((b) => b.text().trim() === '编辑')!
    await editBtn.trigger('click')
    await nextTick()

    expect(wrapper.get('[data-testid="alias-rename-helper"]').text()).toContain(
      '重命名后原聚合标签也会自动加入别名映射，防止下次同步回流',
    )
    wrapper.unmount()
  })
})
