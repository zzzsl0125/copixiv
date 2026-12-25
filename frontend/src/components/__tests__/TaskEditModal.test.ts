import { nextTick } from 'vue'
import { QueryClient, VueQueryPlugin } from '@tanstack/vue-query'
import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { ScheduledTask, TaskMethod } from '../../types'

const mocks = vi.hoisted(() => ({
  getTaskMethods: vi.fn(),
  toastError: vi.fn(),
  toastWarning: vi.fn(),
  toastSuccess: vi.fn(),
  toastInfo: vi.fn(),
}))

vi.mock('../../api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api')>()
  return {
    ...actual,
    taskApi: {
      ...actual.taskApi,
      getTaskMethods: mocks.getTaskMethods,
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
      info: mocks.toastInfo,
    }),
    useSources: () => ({
      getSourceMeta: (source: string) => ({ displayName: source.toUpperCase() }),
    }),
  }
})

import TaskEditModal from '../features/TaskEditModal.vue'

function makeQueryClient() {
  return new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })
}

const SAMPLE_METHODS: TaskMethod[] = [
  {
    name: 'novel_search',
    source: 'pixiv',
    description: '按关键词搜索',
    default_notify: true,
    schedulable: true,
    arguments: [
      {
        name: 'keyword',
        type: 'string',
        required: true,
        nullable: false,
        default: 'R-18',
        description: '搜索关键词',
      },
      {
        name: 'note',
        type: 'string',
        required: false,
        nullable: false,
        default: '',
        description: '可选备注',
      },
      {
        name: 'months',
        type: 'integer',
        required: false,
        nullable: false,
        default: 1,
        min_value: 1,
        max_value: 60,
        description: '向前搜索月数',
      },
      {
        name: 'minlike',
        type: 'integer',
        required: false,
        nullable: false,
        default: 500,
        min_value: 0,
        max_value: null,
        description: '最低收藏数',
      },
      {
        name: 'ratio',
        type: 'number',
        required: false,
        nullable: false,
        default: 1.0,
        min_value: 0.5,
        max_value: 2.5,
        description: '比例系数',
      },
    ],
  },
  {
    name: 'batch_export',
    source: null,
    description: '批量导出',
    default_notify: true,
    schedulable: false,
    arguments: [],
  },
  {
    name: 'legacy_internal',
    source: null,
    description: '另一不可调度任务',
    default_notify: false,
    schedulable: false,
    arguments: [],
  },
  {
    name: 'default_schedulable',
    source: null,
    description: '默认可调度任务',
    default_notify: true,
    schedulable: true,
    arguments: [],
  },
]

function mountModal(task: ScheduledTask | null = null) {
  return mount(TaskEditModal, {
    props: {
      isOpen: true,
      task,
      loading: false,
    },
    global: {
      plugins: [[VueQueryPlugin, { queryClient: makeQueryClient() }]],
      stubs: {
        teleport: true,
        CronInput: true,
      },
    },
  })
}

function makeScheduledTask(overrides: Partial<ScheduledTask> = {}): ScheduledTask {
  return {
    id: 1,
    name: '测试任务',
    task: 'novel_search',
    cron: '0 0 * * *',
    params: {
      keyword: 'R-18',
      note: '',
      months: 3,
      minlike: 100,
      ratio: 1.0,
    },
    is_enabled: true,
    notify: true,
    sort_index: 0,
    ...overrides,
  } as ScheduledTask
}

function optionValues(wrapper: ReturnType<typeof mountModal>): string[] {
  return wrapper
    .findAll('select option')
    .map((o) => o.attributes('value') ?? '')
    .filter((v) => v !== '')
}

function findArgInput(wrapper: ReturnType<typeof mountModal>, argName: string) {
  const row = wrapper
    .findAll('div.flex.items-start')
    .find((el) => el.find('label').exists() && el.find('label').text().startsWith(argName))
  if (!row) throw new Error(`Argument row not found: ${argName}`)
  return row.get('input')
}

describe('TaskEditModal', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mocks.getTaskMethods.mockResolvedValue(SAMPLE_METHODS)
  })

  it('hides schedulable: false methods when creating a new task', async () => {
    const wrapper = mountModal(null)
    await flushPromises()
    await nextTick()

    const values = optionValues(wrapper)
    expect(values).toContain('novel_search')
    expect(values).toContain('default_schedulable')
    expect(values).not.toContain('batch_export')
    expect(values).not.toContain('legacy_internal')

    wrapper.unmount()
  })

  it('keeps the currently edited legacy task visible even when schedulable is false', async () => {
    const wrapper = mountModal(
      makeScheduledTask({
        name: '旧导出任务',
        task: 'batch_export',
        params: {},
      }),
    )
    await flushPromises()
    await nextTick()

    const values = optionValues(wrapper)
    expect(values).toContain('batch_export')
    expect(values).toContain('novel_search')
    expect(values).not.toContain('legacy_internal')
    expect(wrapper.text()).toContain('批量导出')
    expect(wrapper.text()).not.toContain('该方法已从任务目录移除')

    wrapper.unmount()
  })

  it('binds min and max attributes on numeric inputs including 0 and omitted bounds', async () => {
    const wrapper = mountModal(makeScheduledTask())
    await flushPromises()
    await nextTick()

    const monthsInput = findArgInput(wrapper, 'months')
    expect(monthsInput.attributes('type')).toBe('number')
    expect(monthsInput.attributes('min')).toBe('1')
    expect(monthsInput.attributes('max')).toBe('60')

    const minlikeInput = findArgInput(wrapper, 'minlike')
    expect(minlikeInput.attributes('min')).toBe('0')
    expect(minlikeInput.attributes('max')).toBeUndefined()

    const ratioInput = findArgInput(wrapper, 'ratio')
    expect(ratioInput.attributes('min')).toBe('0.5')
    expect(ratioInput.attributes('max')).toBe('2.5')

    wrapper.unmount()
  })

  it('validates min_value and max_value bounds on save and accepts boundary values', async () => {
    const wrapper = mountModal(makeScheduledTask())
    await flushPromises()
    await nextTick()

    const monthsInput = findArgInput(wrapper, 'months')
    const minlikeInput = findArgInput(wrapper, 'minlike')
    const form = wrapper.get('[data-testid="base-modal"] form')

    // Below min_value (1)
    await monthsInput.setValue('0')
    await form.trigger('submit')
    expect(mocks.toastError).toHaveBeenCalledWith('参数 months 不能小于 1')
    expect(wrapper.emitted('save')).toBeUndefined()

    // Above max_value (60)
    mocks.toastError.mockClear()
    await monthsInput.setValue('61')
    await form.trigger('submit')
    expect(mocks.toastError).toHaveBeenCalledWith('参数 months 不能大于 60')
    expect(wrapper.emitted('save')).toBeUndefined()

    // Below min_value = 0 (ensures 0 is not treated as falsy)
    mocks.toastError.mockClear()
    await monthsInput.setValue('1')
    await minlikeInput.setValue('-1')
    await form.trigger('submit')
    expect(mocks.toastError).toHaveBeenCalledWith('参数 minlike 不能小于 0')
    expect(wrapper.emitted('save')).toBeUndefined()

    // Valid boundary values pass
    mocks.toastError.mockClear()
    await monthsInput.setValue('60')
    await minlikeInput.setValue('0')
    await form.trigger('submit')
    expect(mocks.toastError).not.toHaveBeenCalled()
    expect(wrapper.emitted('save')).toHaveLength(1)
    expect(wrapper.emitted('save')![0]![0]).toMatchObject({
      task: 'novel_search',
      params: {
        keyword: 'R-18',
        note: '',
        months: 60,
        minlike: 0,
        ratio: 1,
      },
    })

    wrapper.unmount()
  })

  it('rejects blank required string args and allows blank optional string args', async () => {
    const wrapper = mountModal(makeScheduledTask())
    await flushPromises()
    await nextTick()

    const keywordInput = findArgInput(wrapper, 'keyword')
    const noteInput = findArgInput(wrapper, 'note')
    const form = wrapper.get('[data-testid="base-modal"] form')

    // Whitespace-only required string rejected
    await keywordInput.setValue('   ')
    await noteInput.setValue('   ')
    await form.trigger('submit')
    expect(mocks.toastError).toHaveBeenCalledWith('参数 keyword 不能为空')
    expect(wrapper.emitted('save')).toBeUndefined()

    // Empty required string rejected
    mocks.toastError.mockClear()
    await keywordInput.setValue('')
    await form.trigger('submit')
    expect(mocks.toastError).toHaveBeenCalledWith('参数 keyword 不能为空')
    expect(wrapper.emitted('save')).toBeUndefined()

    // Non-blank required string with blank optional string succeeds
    mocks.toastError.mockClear()
    await keywordInput.setValue('纯爱')
    await noteInput.setValue('')
    await form.trigger('submit')
    expect(mocks.toastError).not.toHaveBeenCalled()
    expect(wrapper.emitted('save')).toHaveLength(1)
    expect(wrapper.emitted('save')![0]![0]).toMatchObject({
      params: {
        keyword: '纯爱',
        note: '',
      },
    })

    wrapper.unmount()
  })
})
