import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'
import SteppedFilterBar, { type SteppedOption } from '../ui/SteppedFilterBar.vue'

const LIKE_OPTIONS: readonly SteppedOption[] = [
  { value: 0, label: '不限' },
  { value: 500, label: '500', waterColor: '#bbf7d0' },
  { value: 2500, label: '2.5k', waterColor: '#fef08a' },
  { value: 5000, label: '5.0k', waterColor: '#fecaca' },
]

const TEXT_OPTIONS: readonly SteppedOption[] = [
  { value: 0, label: '不限' },
  { value: 3000, label: '3.0k' },
  { value: 10000, label: '10.0k' },
  { value: 30000, label: '30.0k' },
]

function mountBar(
  modelValue: number | undefined = 0,
  options: readonly SteppedOption[] = LIKE_OPTIONS,
  testId = 'filter-min-like',
) {
  return mount(SteppedFilterBar, {
    attachTo: document.body,
    props: {
      label: testId === 'filter-min-text' ? '最低字数' : '最低点赞',
      modelValue,
      options,
      testId,
    },
  })
}

describe('SteppedFilterBar', () => {
  it('emits expected value on click and updates aria-pressed', async () => {
    const wrapper = mountBar(0)

    expect(wrapper.get('[data-testid="filter-min-like-opt-0"]').attributes('aria-pressed')).toBe('true')
    expect(wrapper.get('[data-testid="filter-min-like-opt-2500"]').attributes('aria-pressed')).toBe(
      'false',
    )

    await wrapper.get('[data-testid="filter-min-like-opt-2500"]').trigger('click')
    expect(wrapper.emitted('update:modelValue')).toEqual([[2500]])

    await wrapper.setProps({ modelValue: 2500 })
    expect(wrapper.get('[data-testid="filter-min-like-opt-0"]').attributes('aria-pressed')).toBe(
      'false',
    )
    expect(wrapper.get('[data-testid="filter-min-like-opt-2500"]').attributes('aria-pressed')).toBe(
      'true',
    )
    wrapper.unmount()
  })

  it('shows zero water and dry dividers at index 0 (不限)', () => {
    const wrapper = mountBar(0)
    const water = wrapper.get('[data-testid="filter-min-like-water"]')
    const indicator = wrapper.get('[data-testid="filter-min-like-indicator"]')
    const seams = wrapper.findAll('[data-testid="filter-min-like-track"] span.w-px')

    expect(water.classes()).toContain('opacity-0')
    expect(indicator.attributes('style')).toContain('left: 0%')
    expect(indicator.attributes('style')).toContain('width: 25%')

    expect(seams).toHaveLength(3)
    expect(seams[0]!.classes()).toContain('opacity-0')
    expect(seams[1]!.classes()).toContain('opacity-100')
    expect(seams[2]!.classes()).toContain('opacity-100')

    const activeBtn = wrapper.get('[data-testid="filter-min-like-opt-0"]')
    expect(activeBtn.classes()).toContain('text-gray-900')
    expect(activeBtn.classes()).toContain('font-semibold')
    wrapper.unmount()
  })

  it('renders WYSIWYG waterColor and monochrome text hierarchy at index 2 (2.5k)', () => {
    const wrapper = mountBar(2500)
    const water = wrapper.get('[data-testid="filter-min-like-water"]')
    const indicator = wrapper.get('[data-testid="filter-min-like-indicator"]')
    const seams = wrapper.findAll('[data-testid="filter-min-like-track"] span.w-px')

    expect(water.classes()).toContain('opacity-100')
    expect(water.attributes('style')).toContain('width: 75%')
    expect((water.element as HTMLElement).style.backgroundColor).toBe('rgb(254, 240, 138)')

    expect(indicator.attributes('style')).toContain('left: 50%')
    expect(indicator.attributes('style')).toContain('width: 25%')
    expect(indicator.classes()).toContain('bg-white')
    expect(indicator.classes()).toContain('shadow-xs')
    expect(indicator.classes()).not.toContain('ring-1')

    for (const seam of seams) {
      expect(seam.classes()).toContain('opacity-0')
    }

    expect(wrapper.get('[data-testid="filter-min-like-opt-0"]').classes()).toContain('text-gray-700')
    expect(wrapper.get('[data-testid="filter-min-like-opt-500"]').classes()).toContain(
      'text-gray-700',
    )
    const activeBtn = wrapper.get('[data-testid="filter-min-like-opt-2500"]')
    expect(activeBtn.classes()).toContain('text-gray-900')
    expect(activeBtn.classes()).toContain('font-semibold')
    expect(wrapper.get('[data-testid="filter-min-like-opt-5000"]').classes()).toContain(
      'text-gray-500',
    )
    wrapper.unmount()
  })

  it('renders full water width and max tier WYSIWYG color at max stop (5.0k)', () => {
    const wrapper = mountBar(5000)
    const water = wrapper.get('[data-testid="filter-min-like-water"]')
    const indicator = wrapper.get('[data-testid="filter-min-like-indicator"]')

    expect(water.classes()).toContain('opacity-100')
    expect(water.attributes('style')).toContain('width: 100%')
    expect((water.element as HTMLElement).style.backgroundColor).toBe('rgb(254, 202, 202)')
    expect(indicator.attributes('style')).toContain('left: 75%')
    expect(indicator.attributes('style')).toContain('width: 25%')
    wrapper.unmount()
  })

  it('uses neutral gray water band when waterColor is omitted (word count)', () => {
    const wrapper = mountBar(10000, TEXT_OPTIONS, 'filter-min-text')
    const water = wrapper.get('[data-testid="filter-min-text-water"]')

    expect(water.classes()).toContain('opacity-100')
    expect(water.classes()).toContain('bg-gray-300/65')
    expect(water.attributes('style')).toContain('width: 75%')
    expect((water.element as HTMLElement).style.backgroundColor).toBe('')
    wrapper.unmount()
  })

  it('renders silent unselected state for non-preset values and recovers on preset click', async () => {
    const wrapper = mountBar(1234)
    const water = wrapper.get('[data-testid="filter-min-like-water"]')
    const seams = wrapper.findAll('[data-testid="filter-min-like-track"] span.w-px')

    expect(wrapper.find('[data-testid="filter-min-like-indicator"]').exists()).toBe(false)
    expect(water.classes()).toContain('opacity-0')
    expect(wrapper.text()).not.toContain('1234')
    for (const seam of seams) {
      expect(seam.classes()).toContain('opacity-100')
    }

    await wrapper.get('[data-testid="filter-min-like-opt-500"]').trigger('click')
    expect(wrapper.emitted('update:modelValue')).toEqual([[500]])
    wrapper.unmount()
  })

  it('supports keyboard navigation from both preset and non-preset values', async () => {
    const wrapper = mountBar(500)
    const track = wrapper.get('[data-testid="filter-min-like-track"]')

    await track.trigger('keydown', { key: 'ArrowRight' })
    await track.trigger('keydown', { key: 'ArrowLeft' })
    await track.trigger('keydown', { key: 'End' })
    await track.trigger('keydown', { key: 'Home' })

    expect(wrapper.emitted('update:modelValue')).toEqual([[2500], [0], [5000], [0]])

    await wrapper.setProps({ modelValue: 1234 })
    await track.trigger('keydown', { key: 'ArrowRight' })
    await track.trigger('keydown', { key: 'ArrowLeft' })

    expect(wrapper.emitted('update:modelValue')?.slice(4)).toEqual([[2500], [500]])
    wrapper.unmount()
  })

  it('maps pointer drag beyond 4px threshold to column index using Math.floor(ratio * N)', async () => {
    const wrapper = mountBar(0)
    const track = wrapper.get('[data-testid="filter-min-like-track"]')
    const rail = track.element.firstElementChild as HTMLElement

    rail.getBoundingClientRect = () =>
      ({
        left: 0,
        right: 200,
        top: 0,
        bottom: 32,
        width: 200,
        height: 32,
        x: 0,
        y: 0,
        toJSON: () => ({}),
      }) as DOMRect

    await track.trigger('pointerdown', {
      button: 0,
      pointerId: 1,
      pointerType: 'mouse',
      clientX: 10,
    })
    await track.trigger('pointermove', {
      pointerId: 1,
      pointerType: 'mouse',
      clientX: 12,
    })
    expect(wrapper.emitted('update:modelValue')).toBeUndefined()

    await track.trigger('pointermove', {
      pointerId: 1,
      pointerType: 'mouse',
      clientX: 75,
    })
    await track.trigger('pointermove', {
      pointerId: 1,
      pointerType: 'mouse',
      clientX: 120,
    })
    await track.trigger('pointermove', {
      pointerId: 1,
      pointerType: 'mouse',
      clientX: 220,
    })
    await track.trigger('pointerup', {
      pointerId: 1,
      pointerType: 'mouse',
      clientX: 220,
    })

    expect(wrapper.emitted('update:modelValue')).toEqual([[500], [2500], [5000]])

    await wrapper.get('[data-testid="filter-min-like-opt-0"]').trigger('click')
    expect(wrapper.emitted('update:modelValue')).toHaveLength(3)

    await wrapper.get('[data-testid="filter-min-like-opt-500"]').trigger('click')
    expect(wrapper.emitted('update:modelValue')).toHaveLength(4)
    expect(wrapper.emitted('update:modelValue')![3]).toEqual([500])
    wrapper.unmount()
  })
})
