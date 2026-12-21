import { defineComponent, h, nextTick, ref } from 'vue'
import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'
import { Clock, Heart, Shuffle } from '@lucide/vue'
import SegmentedControl, { type SegmentedOption } from '../ui/SegmentedControl.vue'

type SortKey = 'like' | 'id' | 'random'

const SORT_OPTIONS: readonly SegmentedOption<SortKey>[] = [
  { value: 'like', label: '点赞', icon: Heart, testId: 'sort-by-like', title: '按点赞排序' },
  { value: 'id', label: '时间', icon: Clock, testId: 'sort-by-id', title: '按时间排序' },
  { value: 'random', label: '随机', icon: Shuffle, testId: 'sort-by-random' },
]

const MODE_OPTIONS: readonly SegmentedOption<'a' | 'b' | 'c' | 'd'>[] = [
  { value: 'a', label: '选项 A' },
  { value: 'b', label: '选项 B' },
  { value: 'c', label: '选项 C' },
  { value: 'd', label: '选项 D' },
]

describe('SegmentedControl', () => {
  it('renders radiogroup, radio buttons, custom/default testIds, icons, and sliding indicator', async () => {
    const wrapper = mount(SegmentedControl, {
      props: {
        modelValue: 'like',
        options: SORT_OPTIONS,
        ariaLabel: '排序方式',
        testId: 'sort-control',
      },
    })

    const group = wrapper.get('[role="radiogroup"][aria-label="排序方式"]')
    expect(group.attributes('data-testid')).toBe('sort-control')

    const likeBtn = wrapper.get('[data-testid="sort-by-like"]')
    const idBtn = wrapper.get('[data-testid="sort-by-id"]')
    const randomBtn = wrapper.get('[data-testid="sort-by-random"]')

    expect(likeBtn.attributes('role')).toBe('radio')
    expect(likeBtn.attributes('aria-checked')).toBe('true')
    expect(likeBtn.attributes('value')).toBe('like')
    expect(likeBtn.attributes('title')).toBe('按点赞排序')
    expect(likeBtn.find('svg').exists()).toBe(true)
    expect(idBtn.attributes('aria-checked')).toBe('false')
    expect(randomBtn.attributes('aria-checked')).toBe('false')

    const indicator = wrapper.get('[data-testid="sort-control-indicator"]')
    expect(indicator.classes()).toContain('bg-white')
    expect(indicator.classes()).toContain('shadow-xs')
    expect(indicator.attributes('style')).toContain('left: 0%')
    expect(indicator.attributes('style')).toContain('width: 33.3333')

    // Divider adjacent to active index 0 is hidden; divider between 1 and 2 is visible
    const seams = wrapper.findAll('[data-testid="sort-control"] span.w-px')
    expect(seams).toHaveLength(2)
    expect(seams[0]!.classes()).toContain('opacity-0')
    expect(seams[1]!.classes()).toContain('opacity-100')

    await wrapper.setProps({ modelValue: 'id' })
    expect(indicator.attributes('style')).toContain('left: 33.3333')
    expect(seams[0]!.classes()).toContain('opacity-0')
    expect(seams[1]!.classes()).toContain('opacity-0')

    wrapper.unmount()
  })

  it('derives default option testIds and hides indicator when modelValue is unmatched', () => {
    const wrapper = mount(SegmentedControl, {
      props: {
        modelValue: undefined,
        options: MODE_OPTIONS,
        ariaLabel: '模式',
        testId: 'mode',
      },
    })

    expect(wrapper.find('[data-testid="mode-indicator"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="mode-opt-a"]').attributes('aria-checked')).toBe('false')
    expect(wrapper.get('[data-testid="mode-opt-d"]').attributes('aria-checked')).toBe('false')

    const seams = wrapper.findAll('[data-testid="mode"] span.w-px')
    expect(seams).toHaveLength(3)
    for (const seam of seams) {
      expect(seam.classes()).toContain('opacity-100')
    }

    wrapper.unmount()
  })

  it('always emits select even when re-clicking the active option, and emits update:modelValue only on change', async () => {
    const wrapper = mount(SegmentedControl, {
      props: {
        modelValue: 'like',
        options: SORT_OPTIONS,
        testId: 'sort',
      },
    })

    // Re-click already active option -> select fires, update:modelValue does not
    await wrapper.get('[data-testid="sort-by-like"]').trigger('click')
    expect(wrapper.emitted('select')).toEqual([['like']])
    expect(wrapper.emitted('update:modelValue')).toBeUndefined()

    // Click inactive option -> both update:modelValue and select fire
    await wrapper.get('[data-testid="sort-by-id"]').trigger('click')
    expect(wrapper.emitted('update:modelValue')).toEqual([['id']])
    expect(wrapper.emitted('select')).toEqual([['like'], ['id']])

    wrapper.unmount()
  })

  it('ignores clicks on disabled options and when whole control is disabled', async () => {
    const opts: readonly SegmentedOption<SortKey>[] = [
      { value: 'like', label: '点赞' },
      { value: 'id', label: '时间' },
      { value: 'random', label: '随机', disabled: true },
    ]

    const wrapper = mount(SegmentedControl, {
      props: {
        modelValue: 'like',
        options: opts,
        testId: 'sort',
      },
    })

    const randomBtn = wrapper.get('[data-testid="sort-opt-random"]')
    expect((randomBtn.element as HTMLButtonElement).disabled).toBe(true)
    await randomBtn.trigger('click')
    expect(wrapper.emitted('select')).toBeUndefined()
    expect(wrapper.emitted('update:modelValue')).toBeUndefined()

    await wrapper.setProps({ disabled: true })
    const idBtn = wrapper.get('[data-testid="sort-opt-id"]')
    expect((idBtn.element as HTMLButtonElement).disabled).toBe(true)
    await idBtn.trigger('click')
    expect(wrapper.emitted('select')).toBeUndefined()
    expect(wrapper.emitted('update:modelValue')).toBeUndefined()

    wrapper.unmount()
  })

  it('supports keyboard navigation (Arrow keys, Home, End) skipping disabled options and moving focus', async () => {
    const Host = defineComponent({
      components: { SegmentedControl },
      setup() {
        const value = ref<'a' | 'b' | 'c' | 'd'>('a')
        const options: readonly SegmentedOption<'a' | 'b' | 'c' | 'd'>[] = [
          { value: 'a', label: 'A' },
          { value: 'b', label: 'B', disabled: true },
          { value: 'c', label: 'C' },
          { value: 'd', label: 'D', disabled: true },
        ]
        const selects: string[] = []
        return { value, options, selects }
      },
      template: `
        <SegmentedControl
          v-model="value"
          :options="options"
          aria-label="键盘测试"
          test-id="kb"
          @select="selects.push($event)"
        />
      `,
    })

    const wrapper = mount(Host, { attachTo: document.body })
    const group = wrapper.get('[data-testid="kb"]')

    // From 'a' -> ArrowRight skips disabled 'b' and lands on 'c'
    await group.trigger('keydown', { key: 'ArrowRight' })
    await nextTick()
    expect(wrapper.vm.value).toBe('c')
    expect(document.activeElement).toBe(wrapper.get('[data-testid="kb-opt-c"]').element)

    // From 'c' -> ArrowDown skips disabled 'd' and wraps to 'a'
    await group.trigger('keydown', { key: 'ArrowDown' })
    await nextTick()
    expect(wrapper.vm.value).toBe('a')
    expect(document.activeElement).toBe(wrapper.get('[data-testid="kb-opt-a"]').element)

    // From 'a' -> ArrowLeft wraps and skips disabled 'd' to land on 'c'
    await group.trigger('keydown', { key: 'ArrowLeft' })
    await nextTick()
    expect(wrapper.vm.value).toBe('c')
    expect(document.activeElement).toBe(wrapper.get('[data-testid="kb-opt-c"]').element)

    // ArrowUp from 'c' skips disabled 'b' to land on 'a'
    await group.trigger('keydown', { key: 'ArrowUp' })
    await nextTick()
    expect(wrapper.vm.value).toBe('a')

    // End jumps to last enabled ('c', skipping disabled 'd')
    await group.trigger('keydown', { key: 'End' })
    await nextTick()
    expect(wrapper.vm.value).toBe('c')
    expect(document.activeElement).toBe(wrapper.get('[data-testid="kb-opt-c"]').element)

    // Home jumps to first enabled ('a')
    await group.trigger('keydown', { key: 'Home' })
    await nextTick()
    expect(wrapper.vm.value).toBe('a')
    expect(document.activeElement).toBe(wrapper.get('[data-testid="kb-opt-a"]').element)

    expect(wrapper.vm.selects).toEqual(['c', 'a', 'c', 'a', 'c', 'a'])
    wrapper.unmount()
  })

  it('supports optional #option scoped slot with { option, active } and size="sm"', () => {
    const wrapper = mount(SegmentedControl, {
      props: {
        modelValue: 'a',
        options: MODE_OPTIONS.slice(0, 2),
        testId: 'slot-test',
        size: 'sm',
      },
      slots: {
        option: ({ option, active }: { option: SegmentedOption; active: boolean }) =>
          h('span', { class: 'custom-slot' }, `${option.label}:${active ? 'on' : 'off'}`),
      },
    })

    expect(wrapper.get('[data-testid="slot-test-opt-a"]').text()).toBe('选项 A:on')
    expect(wrapper.get('[data-testid="slot-test-opt-b"]').text()).toBe('选项 B:off')
    expect(wrapper.get('[data-testid="slot-test-opt-a"]').classes()).toContain('py-1')

    wrapper.unmount()
  })
})
