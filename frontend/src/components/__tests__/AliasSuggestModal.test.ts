import { nextTick } from 'vue'
import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const mocks = vi.hoisted(() => ({
  suggestTagAliases: vi.fn(),
  createTagAliasesBatch: vi.fn(),
  toastError: vi.fn(),
}))

vi.mock('../../api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api')>()
  return {
    ...actual,
    tagAliasApi: {
      ...actual.tagAliasApi,
      suggestTagAliases: mocks.suggestTagAliases,
      createTagAliasesBatch: mocks.createTagAliasesBatch,
    },
  }
})

vi.mock('../../composables', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../composables')>()
  return {
    ...actual,
    useToast: () => ({
      error: mocks.toastError,
      warning: vi.fn(),
      success: vi.fn(),
      info: vi.fn(),
    }),
  }
})

import AliasSuggestModal from '../features/AliasSuggestModal.vue'

describe('AliasSuggestModal', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('tracks skippedTargets, refetches fresh suggestions after save instead of serving stale batch items, and passes excludeTargets', async () => {
    mocks.suggestTagAliases
      .mockResolvedValueOnce({
        items: [
          {
            target: { id: 1, name: 'tag-skip', reference_count: 10 },
            candidates: [{ id: 11, name: 'tag_skip', reference_count: 2 }],
          },
          {
            target: { id: 2, name: 'NTR', reference_count: 30 },
            candidates: [{ id: 12, name: 'ntr', reference_count: 5 }],
          },
          {
            target: { id: 3, name: 'stale-item', reference_count: 4 },
            candidates: [{ id: 13, name: 'stale_item', reference_count: 1 }],
          },
        ],
        next_cursor: 5,
        next_after_tag: 'stale-item',
      })
      .mockResolvedValueOnce({
        items: [
          {
            target: { id: 4, name: 'fresh-item', reference_count: 20 },
            candidates: [{ id: 14, name: 'fresh_item', reference_count: 3 }],
          },
        ],
        next_cursor: null,
        next_after_tag: null,
      })
    mocks.createTagAliasesBatch.mockResolvedValueOnce([])

    const wrapper = mount(AliasSuggestModal, {
      props: { isOpen: false },
      global: { stubs: { teleport: true } },
    })

    await wrapper.setProps({ isOpen: true })
    await flushPromises()
    expect(wrapper.text()).toContain('tag-skip')

    // Skip first item -> moves to NTR
    const skipBtn = wrapper.findAll('button').find((b) => b.text().trim() === '跳过')!
    await skipBtn.trigger('click')
    await nextTick()
    expect(wrapper.text()).toContain('NTR')

    // Select candidate 'ntr' and save
    await wrapper.find('[role="checkbox"]').trigger('click')
    await wrapper.get('[data-testid="base-modal"] form').trigger('submit')
    await flushPromises()

    expect(mocks.createTagAliasesBatch).toHaveBeenCalledWith(['ntr'], 'NTR')
    // Must refetch from server with excludeTargets containing 'tag-skip', NOT show 'stale-item'
    expect(mocks.suggestTagAliases).toHaveBeenLastCalledWith(5, 0, undefined, {
      afterTag: undefined,
      excludeTargets: ['tag-skip'],
    })
    expect(wrapper.text()).toContain('fresh-item')
    expect(wrapper.text()).not.toContain('stale-item')
    wrapper.unmount()
  })

  it('merges target + checked candidates together into customTarget with live preview', async () => {
    mocks.suggestTagAliases.mockResolvedValueOnce({
      items: [
        {
          target: { id: 1, name: '原創', reference_count: 25 },
          candidates: [
            { id: 2, name: '原创作品', reference_count: 10 },
            { id: 3, name: 'original', reference_count: 8 },
          ],
        },
      ],
      next_cursor: null,
      next_after_tag: null,
    })
    mocks.suggestTagAliases.mockResolvedValueOnce({ items: [], next_cursor: null, next_after_tag: null })
    mocks.createTagAliasesBatch.mockResolvedValueOnce([])

    const wrapper = mount(AliasSuggestModal, {
      props: { isOpen: false },
      global: { stubs: { teleport: true } },
    })

    await wrapper.setProps({ isOpen: true })
    await flushPromises()

    const checkboxes = wrapper.findAll('[role="checkbox"]')
    await checkboxes[0]!.trigger('click')
    await checkboxes[1]!.trigger('click')

    const customInput = wrapper.find('input[placeholder="留空则使用选项 1"]')
    await customInput.setValue('原创')
    await nextTick()

    const preview = wrapper.get('[data-testid="custom-merge-preview"]')
    expect(preview.text()).toContain('将合并 [原創, 原创作品, original] → 原创')

    await wrapper.get('[data-testid="base-modal"] form').trigger('submit')
    await flushPromises()

    expect(mocks.createTagAliasesBatch).toHaveBeenCalledWith(['原創', '原创作品', 'original'], '原创')
    wrapper.unmount()
  })

  it('supports select-all/deselect-all and quick candidate filter when >8 candidates exist', async () => {
    const candidates = Array.from({ length: 10 }, (_, i) => ({
      id: i + 100,
      name: i < 3 ? `alpha-${i}` : `beta-${i}`,
      reference_count: 10 - i,
    }))
    mocks.suggestTagAliases.mockResolvedValueOnce({
      items: [
        {
          target: { id: 1, name: 'main-tag', reference_count: 50 },
          candidates,
        },
      ],
      next_cursor: null,
      next_after_tag: null,
    })

    const wrapper = mount(AliasSuggestModal, {
      props: { isOpen: false },
      global: { stubs: { teleport: true } },
    })

    await wrapper.setProps({ isOpen: true })
    await flushPromises()

    const filterInput = wrapper.get('[data-testid="candidate-filter-input"]')
    await filterInput.setValue('alpha')
    await nextTick()

    expect(wrapper.findAll('[role="checkbox"]')).toHaveLength(3)

    const toggleAllBtn = wrapper.get('[data-testid="toggle-select-all-candidates"]')
    expect(toggleAllBtn.text()).toContain('全选')
    await toggleAllBtn.trigger('click')
    await nextTick()

    expect(toggleAllBtn.text()).toContain('取消全选')
    expect(wrapper.text()).toContain('已选 3 / 10')

    await toggleAllBtn.trigger('click')
    await nextTick()
    expect(wrapper.text()).toContain('已选 0 / 10')
    wrapper.unmount()
  })
})
