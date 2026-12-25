import { nextTick } from 'vue'
import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const apiMocks = vi.hoisted(() => ({
  listTags: vi.fn(),
}))

vi.mock('../../api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api')>()
  return {
    ...actual,
    tagsApi: {
      ...actual.tagsApi,
      listTags: apiMocks.listTags,
    },
  }
})

import TagChipInput from '../features/TagChipInput.vue'

describe('TagChipInput', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.useFakeTimers()
    apiMocks.listTags.mockResolvedValue({ items: [], total: 0 })
  })

  afterEach(() => {
    vi.useRealTimers()
  })

  it('preserves internal spaces in multi-word tags and splits on configured punctuation separators', async () => {
    const wrapper = mount(TagChipInput, {
      props: {
        modelValue: [],
        mode: 'chips',
        autocomplete: false,
        inputTestId: 'tag-input',
      },
    })

    const input = wrapper.get('[data-testid="tag-input"]')
    await input.setValue('sci-fi sf, slice of life，tag1/tag2#tag3|tag4、tag5')
    await input.trigger('keydown', { key: 'Enter' })

    const emitted = wrapper.emitted('update:modelValue')
    expect(emitted).toBeTruthy()
    expect(emitted![0]![0]).toEqual([
      'sci-fi sf',
      'slice of life',
      'tag1',
      'tag2',
      'tag3',
      'tag4',
      'tag5',
    ])
    wrapper.unmount()
  })

  it('shows debounced autocomplete suggestions with count/preference badges and supports keyboard navigation', async () => {
    apiMocks.listTags.mockResolvedValue({
      items: [
        { name: 'sci-fi sf', reference_count: 42, preference: 'favourite', alias_count: 1 },
        { name: 'scifi drama', reference_count: 12, preference: 'blocked', alias_count: 0 },
        { name: 'already-selected', reference_count: 99, preference: null, alias_count: 0 },
      ],
      total: 3,
    })

    const wrapper = mount(TagChipInput, {
      props: {
        modelValue: ['already-selected'],
        mode: 'chips',
        inputTestId: 'tag-input',
      },
    })

    const input = wrapper.get('[data-testid="tag-input"]')
    await input.trigger('focus')
    await input.setValue('sci')
    await vi.advanceTimersByTimeAsync(200)
    await flushPromises()
    await nextTick()

    expect(apiMocks.listTags).toHaveBeenCalledWith(
      { q: 'sci', limit: 12 },
      expect.any(AbortSignal),
    )

    const options = wrapper.findAll('[data-testid="tag-autocomplete-option"]')
    // Already-selected tag is filtered out.
    expect(options).toHaveLength(2)
    expect(options[0]!.text()).toContain('sci-fi sf')
    expect(options[0]!.text()).toContain('喜爱')
    expect(options[0]!.text()).toContain('42')
    expect(options[1]!.text()).toContain('scifi drama')
    expect(options[1]!.text()).toContain('厌恶')

    // ArrowDown twice -> selects 2nd option; ArrowUp -> back to 1st; Enter selects 1st.
    await input.trigger('keydown', { key: 'ArrowDown' })
    await input.trigger('keydown', { key: 'ArrowDown' })
    await input.trigger('keydown', { key: 'ArrowUp' })
    await input.trigger('keydown', { key: 'Enter' })

    expect(wrapper.emitted('update:modelValue')?.[0]?.[0]).toEqual([
      'already-selected',
      'sci-fi sf',
    ])
    expect(wrapper.find('[data-testid="tag-autocomplete-dropdown"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('closes autocomplete on Escape and selects cleanly on mousedown without losing state', async () => {
    apiMocks.listTags.mockResolvedValue({
      items: [{ name: 'fantasy', reference_count: 18, preference: null, alias_count: 0 }],
      total: 1,
    })

    const wrapper = mount(TagChipInput, {
      props: {
        modelValue: [],
        mode: 'chips',
        inputTestId: 'tag-input',
      },
    })

    const input = wrapper.get('[data-testid="tag-input"]')
    await input.trigger('focus')
    await input.setValue('fan')
    await vi.advanceTimersByTimeAsync(200)
    await flushPromises()
    await nextTick()

    expect(wrapper.find('[data-testid="tag-autocomplete-dropdown"]').exists()).toBe(true)
    await input.trigger('keydown', { key: 'Escape' })
    expect(wrapper.find('[data-testid="tag-autocomplete-dropdown"]').exists()).toBe(false)

    // Trigger again and select via mousedown
    await input.setValue('fant')
    await vi.advanceTimersByTimeAsync(200)
    await flushPromises()
    await nextTick()

    await wrapper.get('[data-testid="tag-autocomplete-option"]').trigger('mousedown')
    expect(wrapper.emitted('update:modelValue')?.[0]?.[0]).toEqual(['fantasy'])
    wrapper.unmount()
  })

  it('stays gracefully silent when tagsApi.listTags rejects', async () => {
    apiMocks.listTags.mockRejectedValueOnce(new Error('network error'))

    const wrapper = mount(TagChipInput, {
      props: {
        modelValue: [],
        mode: 'chips',
        inputTestId: 'tag-input',
      },
    })

    const input = wrapper.get('[data-testid="tag-input"]')
    await input.trigger('focus')
    await input.setValue('err-tag')
    await vi.advanceTimersByTimeAsync(200)
    await flushPromises()
    await nextTick()

    expect(wrapper.find('[data-testid="tag-autocomplete-dropdown"]').exists()).toBe(false)
    await input.trigger('keydown', { key: 'Enter' })
    expect(wrapper.emitted('update:modelValue')?.[0]?.[0]).toEqual(['err-tag'])
    wrapper.unmount()
  })
})
