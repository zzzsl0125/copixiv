import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { nextTick } from 'vue'
import type { ScheduledTask, TaskMethod } from '../../types'

const mocks = vi.hoisted(() => ({
  getTaskMethods: vi.fn<() => Promise<TaskMethod[]>>(),
  toastError: vi.fn(),
}))

vi.mock('../../api', () => ({
  taskApi: {
    getTaskMethods: mocks.getTaskMethods,
  },
  getApiErrorMessage: (_err: unknown, fallback: string) => fallback,
}))

vi.mock('../../composables', () => ({
  useToast: () => ({
    error: mocks.toastError,
    success: vi.fn(),
    info: vi.fn(),
    warning: vi.fn(),
  }),
}))

import ScheduledTaskList from '../features/ScheduledTaskList.vue'
import TaskEditModal from '../features/TaskEditModal.vue'

describe('TaskEditModal method grouping, source badges, and per-task notify', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('groups methods into 通用任务 and Pixiv 专用 with scope badges and removed-task fallback', async () => {
    mocks.getTaskMethods.mockResolvedValue([
      {
        name: 'source_fetch',
        description: '从指定或自动识别的书源抓取书本/系列/章节',
        source: null,
        default_notify: true,
        arguments: [
          {
            name: 'refs',
            type: 'array',
            required: false,
            nullable: false,
            default: [],
            description: null,
          },
        ],
      },
      {
        name: 'failed_retry',
        description: '重试「下载失败」清单中的小说（留空可定时自动重试）',
        source: null,
        default_notify: true,
        arguments: [],
      },
      {
        name: 'novel_follow',
        description: '抓取指定pixiv账号中关注的作者的新作',
        source: 'pixiv',
        default_notify: true,
        arguments: [],
      },
    ])

    const legacyTask: ScheduledTask = {
      id: 8,
      name: '爬取小说',
      task: 'novel_fetch',
      cron: '0 0 * * *',
      params: { id: null, redownload: true },
      is_enabled: false,
      notify: true,
      sort_index: 0,
    }

    const wrapper = mount(TaskEditModal, {
      props: {
        isOpen: true,
        task: legacyTask,
        loading: false,
      },
      global: {
        stubs: { teleport: true },
      },
    })

    await flushPromises()
    await nextTick()

    const optgroups = wrapper.findAll('optgroup')
    expect(optgroups.map((g) => g.attributes('label'))).toEqual(['通用任务', 'Pixiv 专用'])
    expect(optgroups[0].findAll('option').map((o) => o.text())).toEqual([
      'source_fetch',
      'failed_retry',
    ])
    expect(optgroups[1].findAll('option').map((o) => o.text())).toEqual(['novel_follow'])

    // Legacy removed task keeps a disabled fallback option + 已移除 badge
    const fallbackOption = wrapper.find('option[value="novel_fetch"]')
    expect(fallbackOption.exists()).toBe(true)
    expect(fallbackOption.text()).toContain('novel_fetch（已移除）')
    expect((fallbackOption.element as HTMLOptionElement).disabled).toBe(true)
    expect(wrapper.text()).toContain('已移除')
    expect(wrapper.text()).toContain('该方法已从任务目录移除')

    // Switch to a common method -> 通用 badge
    await wrapper.get('select').setValue('source_fetch')
    await nextTick()
    expect(wrapper.text()).toContain('通用')
    expect(wrapper.text()).toContain('从指定或自动识别的书源抓取书本/系列/章节')

    // Switch to a Pixiv-specific method -> Pixiv 专用 badge
    await wrapper.get('select').setValue('novel_follow')
    await nextTick()
    expect(wrapper.text()).toContain('Pixiv 专用')
    expect(wrapper.text()).toContain('抓取指定pixiv账号中关注的作者的新作')

    wrapper.unmount()
  })

  it('defaults notify checkbox from method.default_notify for new tasks and emits notify on save', async () => {
    mocks.getTaskMethods.mockResolvedValue([
      {
        name: 'fix_series_index',
        description: '修复缺失章节号',
        source: 'pixiv',
        default_notify: false,
        arguments: [],
      },
      {
        name: 'novel_follow',
        description: '抓取关注作者新作',
        source: 'pixiv',
        default_notify: true,
        arguments: [],
      },
    ])

    const createWrapper = mount(TaskEditModal, {
      props: {
        isOpen: true,
        task: null,
        loading: false,
      },
      global: {
        stubs: { teleport: true },
      },
    })
    await flushPromises()
    await nextTick()

    // Selecting fix_series_index automatically sets notify checkbox to false
    await createWrapper.get('select').setValue('fix_series_index')
    await nextTick()
    const notifyCheckbox = createWrapper.get(
      '[data-testid="task-notify-checkbox"] button[role="checkbox"]',
    )
    expect(notifyCheckbox.attributes('aria-checked')).toBe('false')

    // Switching to novel_follow sets notify checkbox back to true
    await createWrapper.get('select').setValue('novel_follow')
    await nextTick()
    expect(notifyCheckbox.attributes('aria-checked')).toBe('true')

    // User manually unchecks notify -> emits notify: false
    await notifyCheckbox.trigger('click')
    await nextTick()
    expect(notifyCheckbox.attributes('aria-checked')).toBe('false')
    await createWrapper.get('form').trigger('submit')
    const emittedCreate = createWrapper.emitted('save')
    expect(emittedCreate?.[0][0]).toMatchObject({
      task: 'novel_follow',
      notify: false,
    })
    createWrapper.unmount()

    // Editing an existing task preserves its persisted notify flag regardless of method default_notify
    const existingTask: ScheduledTask = {
      id: 12,
      name: '静默追更',
      task: 'novel_follow',
      cron: '0 4 * * *',
      params: {},
      is_enabled: true,
      notify: false,
      sort_index: 0,
    }
    const editWrapper = mount(TaskEditModal, {
      props: {
        isOpen: true,
        task: existingTask,
        loading: false,
      },
      global: {
        stubs: { teleport: true },
      },
    })
    await flushPromises()
    await nextTick()
    expect(
      editWrapper
        .get('[data-testid="task-notify-checkbox"] button[role="checkbox"]')
        .attributes('aria-checked'),
    ).toBe('false')
    editWrapper.unmount()
  })

  it('ScheduledTaskList renders dedicated notify column with 通知/不通知 pill buttons and emits toggle-notify', async () => {
    const tasks: ScheduledTask[] = [
      {
        id: 1,
        name: 'Task A',
        task: 'novel_follow',
        cron: '0 * * * *',
        params: {},
        is_enabled: true,
        notify: true,
        sort_index: 0,
      },
      {
        id: 2,
        name: 'Task B',
        task: 'fix_series_index',
        cron: '0 2 * * *',
        params: {},
        is_enabled: false,
        notify: false,
        sort_index: 1,
      },
    ]

    const listWrapper = mount(ScheduledTaskList, {
      props: {
        tasks,
        loading: false,
      },
    })

    const headerLabels = listWrapper.findAll('thead th').map((th) => th.text().trim())
    expect(headerLabels).toContain('名称')
    expect(headerLabels).toContain('时间')
    expect(headerLabels).toContain('状态')
    expect(headerLabels).toContain('通知')
    expect(headerLabels).toContain('操作')

    const bellBtns = listWrapper.findAll('[data-testid="toggle-task-notify"]')
    expect(bellBtns).toHaveLength(2)
    expect(bellBtns[0]!.text().trim()).toBe('通知')
    expect(bellBtns[1]!.text().trim()).toBe('不通知')
    expect(bellBtns[0]!.attributes('aria-label')).toBe('关闭该任务通知')
    expect(bellBtns[1]!.attributes('aria-label')).toBe('开启该任务通知')

    await bellBtns[0]!.trigger('click')
    expect(listWrapper.emitted('toggle-notify')).toEqual([[tasks[0]]])
    listWrapper.unmount()
  })

  it('renders options dropdowns (coerced to integer) and tri-state select for nullable booleans', async () => {
    mocks.getTaskMethods.mockResolvedValue([
      {
        name: 'source_fetch',
        description: '从指定或自动识别的书源抓取书本/系列/章节',
        source: null,
        default_notify: true,
        arguments: [
          {
            name: 'refs',
            type: 'array',
            required: false,
            nullable: false,
            default: [],
            description: null,
          },
          {
            name: 'force',
            type: 'boolean',
            required: false,
            nullable: true,
            default: null,
            description: '留空自动判断',
          },
        ],
      },
      {
        name: 'esj_ranking',
        description: 'ESJ 排行榜',
        source: 'esj',
        default_notify: true,
        arguments: [
          {
            name: 'category',
            type: 'integer',
            required: false,
            nullable: false,
            default: 2,
            description: 'ESJ 分类',
            options: [
              { value: 0, label: '全部 (0)' },
              { value: 1, label: '日轻 (1)' },
              { value: 2, label: '原创 (2)' },
            ],
          },
        ],
      },
    ])

    const wrapper = mount(TaskEditModal, {
      props: {
        isOpen: true,
        task: null,
        loading: false,
      },
      global: {
        stubs: { teleport: true },
      },
    })
    await flushPromises()
    await nextTick()

    // Nullable boolean defaults to auto ("" -> null) and preserves true/false selections
    await wrapper.get('select').setValue('source_fetch')
    await nextTick()
    const forceSelect = wrapper.get('[data-testid="task-arg-force"]')
    expect((forceSelect.element as HTMLSelectElement).value).toBe('')

    await wrapper.get('form').trigger('submit')
    expect(wrapper.emitted('save')?.[0]?.[0]).toMatchObject({
      task: 'source_fetch',
      params: { refs: [], force: null },
    })

    await forceSelect.setValue('true')
    await wrapper.get('form').trigger('submit')
    expect(wrapper.emitted('save')?.[1]?.[0]).toMatchObject({
      params: { force: true },
    })

    await forceSelect.setValue('false')
    await wrapper.get('form').trigger('submit')
    expect(wrapper.emitted('save')?.[2]?.[0]).toMatchObject({
      params: { force: false },
    })

    // Options dropdown renders labels and coerces selected integer values cleanly
    await wrapper.get('select').setValue('esj_ranking')
    await nextTick()
    const categorySelect = wrapper.get('[data-testid="task-arg-category"]')
    const optionLabels = categorySelect.findAll('option').map((o) => o.text())
    expect(optionLabels).toEqual(['全部 (0)', '日轻 (1)', '原创 (2)'])
    await categorySelect.setValue('1')
    await wrapper.get('form').trigger('submit')
    expect(wrapper.emitted('save')?.[3]?.[0]).toMatchObject({
      task: 'esj_ranking',
      params: { category: 1 },
    })

    wrapper.unmount()
  })
})
