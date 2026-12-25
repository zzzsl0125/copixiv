import { defineComponent, h, nextTick } from 'vue'
import { QueryClient, VueQueryPlugin } from '@tanstack/vue-query'
import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { TaskHistory } from '../../types'

const mocks = vi.hoisted(() => ({
  getTaskLog: vi.fn(),
  failedList: vi.fn(),
  getTagPreferences: vi.fn(),
  getTagAliases: vi.fn(),
  replaceTagAliasGroup: vi.fn(),
  deleteTagAliasGroup: vi.fn(),
  suggestTagAliases: vi.fn(),
  createTagAliasesBatch: vi.fn(),
  toastError: vi.fn(),
  toastWarning: vi.fn(),
  toastSuccess: vi.fn(),
  confirm: vi.fn().mockResolvedValue(true),
}))

vi.mock('../../api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api')>()
  return {
    ...actual,
    taskApi: {
      ...actual.taskApi,
      getTaskLog: mocks.getTaskLog,
    },
    failedNovelApi: {
      ...actual.failedNovelApi,
      list: mocks.failedList,
    },
    tagPreferenceApi: {
      ...actual.tagPreferenceApi,
      getTagPreferences: mocks.getTagPreferences,
    },
    tagAliasApi: {
      ...actual.tagAliasApi,
      getTagAliases: mocks.getTagAliases,
      replaceTagAliasGroup: mocks.replaceTagAliasGroup,
      deleteTagAliasGroup: mocks.deleteTagAliasGroup,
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
      warning: mocks.toastWarning,
      success: mocks.toastSuccess,
      info: vi.fn(),
    }),
    useConfirm: () => ({ confirm: mocks.confirm }),
    useSystem: () => ({
      systemConfig: { value: { exclude_blocked_tag_novels: true, failed_max_retries: 3 } },
      updateConfig: vi.fn(),
      isUpdatingConfig: { value: false },
    }),
  }
})

import TaskHistoryList from '../features/TaskHistoryList.vue'
import AliasSuggestModal from '../features/AliasSuggestModal.vue'
import FailedNovels from '../../views/FailedNovels.vue'
import TagManagement from '../../views/TagManagement.vue'

function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (reason?: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

function makeQueryClient() {
  return new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })
}

function makeHistoryItem(overrides: Partial<TaskHistory>): TaskHistory {
  return {
    id: 1,
    name: '任务 1',
    task_func: 'sync_all',
    status: 'success',
    has_log: true,
    arguments: {},
    result: {},
    start_time: '2026-12-01T00:00:00Z',
    duration: 1.5,
    ...overrides,
  } as TaskHistory
}

describe('Views & modals audit regressions', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mocks.confirm.mockResolvedValue(true)
    mocks.getTagPreferences.mockResolvedValue([])
    mocks.getTagAliases.mockResolvedValue([])
  })

  it('TaskHistoryList guards against stale log responses and ignores name-only batch_export fallback', async () => {
    const req1 = deferred<{ log: string }>()
    const req2 = deferred<{ log: string }>()
    mocks.getTaskLog
      .mockImplementationOnce((_id: number, _signal?: AbortSignal) => req1.promise)
      .mockImplementationOnce((_id: number, _signal?: AbortSignal) => req2.promise)

    const wrapper = mount(TaskHistoryList, {
      props: {
        history: [
          makeHistoryItem({ id: 1, name: 'batch_export', task_func: 'other_task' }),
          makeHistoryItem({ id: 2, name: '任务 2', task_func: 'sync_all' }),
        ],
        loading: false,
        hasMore: false,
      },
      global: {
        stubs: {
          teleport: true,
          SlideOverDrawer: defineComponent({
            props: { open: Boolean, title: String },
            emits: ['close'],
            setup(props, { slots }) {
              return () => (props.open ? h('div', { 'data-testid': 'drawer' }, slots.default?.()) : null)
            },
          }),
        },
      },
    })

    // Name-only match "batch_export" must NOT render export download button.
    expect(wrapper.text()).not.toContain('下载')

    const logButtons = wrapper.findAll('button').filter((b) => b.text().includes('日志'))
    expect(logButtons).toHaveLength(2)

    await logButtons[0]!.trigger('click')
    await nextTick()
    expect(wrapper.find('[data-testid="task-log-loading"]').exists()).toBe(true)

    await logButtons[1]!.trigger('click')
    const firstSignal = mocks.getTaskLog.mock.calls[0]![1] as AbortSignal
    expect(firstSignal.aborted).toBe(true)

    req2.resolve({ log: 'LOG-TWO' })
    await flushPromises()
    expect(wrapper.text()).toContain('LOG-TWO')

    // Stale first response must NOT overwrite drawer content.
    req1.resolve({ log: 'STALE-ONE' })
    await flushPromises()
    expect(wrapper.text()).toContain('LOG-TWO')
    expect(wrapper.text()).not.toContain('STALE-ONE')
  })

  it('FailedNovels hides EmptyState when load fails and does not double-toast', async () => {
    mocks.failedList.mockRejectedValueOnce(new Error('服务不可用'))
    const wrapper = mount(FailedNovels, {
      global: {
        plugins: [[VueQueryPlugin, { queryClient: makeQueryClient() }]],
        stubs: { PageHeader: true },
      },
    })
    await flushPromises()

    expect(wrapper.text()).toContain('服务不可用')
    expect(wrapper.text()).not.toContain('暂无失败记录')
    expect(mocks.toastError).not.toHaveBeenCalled()
  })

  it('TagManagement shows inline ErrorAlert on load failure and invalidates prefs/novels on alias delete', async () => {
    mocks.getTagPreferences.mockRejectedValueOnce(new Error('标签加载失败'))
    const qc = makeQueryClient()
    const invalidateSpy = vi.spyOn(qc, 'invalidateQueries')

    const wrapper = mount(TagManagement, {
      global: {
        plugins: [[VueQueryPlugin, { queryClient: qc }]],
        stubs: {
          PageHeader: true,
          AliasSuggestModal: true,
          BaseModal: defineComponent({
            props: { isOpen: Boolean, title: String },
            emits: ['close', 'confirm'],
            setup(props, { slots }) {
              return () => (props.isOpen ? h('div', { 'data-testid': 'modal' }, slots.default?.()) : null)
            },
          }),
        },
      },
    })
    await flushPromises()

    expect(wrapper.text()).toContain('标签加载失败')
    expect(mocks.toastError).not.toHaveBeenCalled()

    // Switch to alias tab with one group and delete it -> invalidates aliases, prefs, and novels.
    mocks.getTagAliases.mockResolvedValueOnce([{ id: 1, source: 'old', target: 'new' }])
    mocks.deleteTagAliasGroup.mockResolvedValueOnce(undefined)
    const aliasTab = wrapper.findAll('button').find((b) => b.text().includes('标签别名映射'))
    await aliasTab!.trigger('mousedown', { button: 0 })
    await aliasTab!.trigger('click')
    await flushPromises()
    await nextTick()

    const deleteBtn = wrapper.findAll('button').find((b) => b.text().trim() === '删除')
    await deleteBtn!.trigger('click')
    await flushPromises()

    expect(mocks.deleteTagAliasGroup).toHaveBeenCalledWith('new')
    const invalidatedKeys = invalidateSpy.mock.calls.map((c) => JSON.stringify(c[0]))
    expect(invalidatedKeys.some((k) => k.includes('tag-preferences'))).toBe(true)
    expect(invalidatedKeys.some((k) => k.includes('tag-aliases'))).toBe(true)
    expect(invalidatedKeys.some((k) => k.includes('novels'))).toBe(true)
  })

  it('AliasSuggestModal disables confirm when nothing selected and resets offset after save', async () => {
    mocks.suggestTagAliases.mockResolvedValueOnce({
      items: [
        {
          target: { id: 1, name: 'NTR', reference_count: 10 },
          candidates: [{ id: 2, name: 'ntr', reference_count: 3 }],
        },
      ],
      next_cursor: 5,
    })
    mocks.createTagAliasesBatch.mockResolvedValueOnce(undefined)
    mocks.suggestTagAliases.mockResolvedValueOnce({ items: [], next_cursor: null })

    const wrapper = mount(AliasSuggestModal, {
      props: { isOpen: false },
      global: { stubs: { teleport: true } },
    })
    await wrapper.setProps({ isOpen: true })
    await flushPromises()

    const confirmBtn = () => wrapper.findAll('button').find((b) => b.text().includes('保存并继续'))!
    expect((confirmBtn().element as HTMLButtonElement).disabled).toBe(true)

    const checkbox = wrapper.find('[role="checkbox"]')
    await checkbox.trigger('click')
    expect((confirmBtn().element as HTMLButtonElement).disabled).toBe(false)

    await wrapper.get('[data-testid="base-modal"] form').trigger('submit')
    await flushPromises()

    expect(mocks.createTagAliasesBatch).toHaveBeenCalledWith(['ntr'], 'NTR')
    // Second fetch after mutating aliases must pass offset 0 (not stale next_cursor 5).
    expect(mocks.suggestTagAliases).toHaveBeenLastCalledWith(5, 0, undefined)
    // With no remaining suggestion, confirm must be disabled again.
    expect((confirmBtn().element as HTMLButtonElement).disabled).toBe(true)
  })
})
