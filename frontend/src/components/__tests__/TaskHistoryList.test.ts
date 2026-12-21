import { mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { TaskHistory } from '../../types'

const mocks = vi.hoisted(() => ({
  exportDownloadUrl: vi.fn((id: number) => `/api/novels/export/${id}/download`),
  getTaskLog: vi.fn(),
  downloadUrl: vi.fn(),
}))

vi.mock('../../api', () => ({
  novelApi: {
    exportDownloadUrl: mocks.exportDownloadUrl,
  },
  taskApi: {
    getTaskLog: mocks.getTaskLog,
  },
  getApiErrorMessage: (_err: unknown, fallback: string) => fallback,
}))

vi.mock('../../lib/utils', () => ({
  downloadUrl: mocks.downloadUrl,
}))

import TaskHistoryList from '../features/TaskHistoryList.vue'

function makeHistory(overrides: Partial<TaskHistory> = {}): TaskHistory {
  return {
    id: 1,
    name: '抓取作者',
    task_func: 'author_fetch',
    status: 'success',
    start_time: '2026-05-01T10:00:00Z',
    end_time: '2026-05-01T10:01:00Z',
    duration: 12.34,
    has_log: false,
    arguments: null,
    progress: null,
    result: null,
    ...overrides,
  }
}

describe('TaskHistoryList', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('renders live progress for running and pending tasks', () => {
    const wrapper = mount(TaskHistoryList, {
      props: {
        history: [
          makeHistory({
            id: 1,
            name: '同步小说',
            status: 'running',
            progress: '正在下载第 3/10 章…',
            result: null,
          }),
          makeHistory({
            id: 2,
            name: '排队任务',
            status: 'pending',
            progress: '等待调度槽位',
            result: null,
          }),
        ],
        loading: false,
        hasMore: false,
      },
    })

    const progressEls = wrapper.findAll('[data-testid="task-progress"]')
    expect(progressEls).toHaveLength(2)
    expect(progressEls[0]!.text()).toBe('正在下载第 3/10 章…')
    expect(progressEls[0]!.classes()).toContain('text-blue-600')
    expect(progressEls[1]!.text()).toBe('等待调度槽位')
    expect(wrapper.find('[data-testid="task-summary"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('renders finished non-export summary normally and failed summary in red', () => {
    const wrapper = mount(TaskHistoryList, {
      props: {
        history: [
          makeHistory({
            id: 10,
            name: '作者追更',
            status: 'success',
            result: { summary: '新增 4 篇，跳过 12 篇', new_novels_count: 4 },
          }),
          makeHistory({
            id: 11,
            name: 'ESJ 抓取',
            status: 'failed',
            result: { summary: 'Cookie 已失效（403）' },
          }),
        ],
        loading: false,
        hasMore: false,
      },
    })

    const summaries = wrapper.findAll('[data-testid="task-summary"]')
    expect(summaries).toHaveLength(2)

    expect(summaries[0]!.text()).toBe('新增 4 篇，跳过 12 篇')
    expect(summaries[0]!.classes()).toContain('text-gray-600')
    expect(summaries[0]!.classes()).not.toContain('text-red-600')

    expect(summaries[1]!.text()).toBe('Cookie 已失效（403）')
    expect(summaries[1]!.classes()).toContain('text-red-600')
    expect(summaries[1]!.classes()).toContain('font-medium')
    wrapper.unmount()
  })

  it('uses unified summary for batch_export and shows download button only when successful', async () => {
    const wrapper = mount(TaskHistoryList, {
      props: {
        history: [
          makeHistory({
            id: 21,
            name: 'batch_export',
            task_func: 'batch_export',
            status: 'running',
            progress: '批量导出进行中：打包中 4/8 篇',
            arguments: { novel_ids: [1, 2, 3, 4, 5, 6, 7, 8], format_mode: 'prefer_epub' },
          }),
          makeHistory({
            id: 22,
            name: 'batch_export',
            task_func: 'batch_export',
            status: 'success',
            result: { summary: '批量导出完成：共 8 篇（2.4 MB），可在任务管理点击下载' },
            arguments: { novel_ids: [1, 2, 3, 4, 5, 6, 7, 8], format_mode: 'prefer_epub' },
          }),
        ],
        loading: false,
        hasMore: false,
      },
    })

    const rows = wrapper.findAll('li')
    expect(rows).toHaveLength(2)

    expect(rows[0]!.get('[data-testid="task-progress"]').text()).toBe(
      '批量导出进行中：打包中 4/8 篇',
    )
    expect(rows[0]!.text()).not.toContain('下载')

    expect(rows[1]!.get('[data-testid="task-summary"]').text()).toBe(
      '批量导出完成：共 8 篇（2.4 MB），可在任务管理点击下载',
    )
    const downloadBtn = rows[1]!.findAll('button').find((b) => b.text().includes('下载'))
    expect(downloadBtn).toBeTruthy()
    await downloadBtn!.trigger('click')
    expect(mocks.exportDownloadUrl).toHaveBeenCalledWith(22)
    expect(mocks.downloadUrl).toHaveBeenCalledWith('/api/novels/export/22/download')
    wrapper.unmount()
  })

  it('hides empty/null arguments and compactly formats arrays in non-empty arguments', () => {
    const wrapper = mount(TaskHistoryList, {
      props: {
        history: [
          makeHistory({ id: 31, name: '空对象参数', arguments: {} }),
          makeHistory({ id: 32, name: '空值参数', arguments: null }),
          makeHistory({
            id: 33,
            name: '批量操作',
            arguments: {
              novel_ids: [1, 2, 3, 4, 5, 6, 7, 8],
              tags: ['奇幻', '日常'],
              format_mode: 'txt',
            },
          }),
        ],
        loading: false,
        hasMore: false,
      },
    })

    const rows = wrapper.findAll('li')
    expect(rows[0]!.find('[data-testid="task-args"]').exists()).toBe(false)
    expect(rows[1]!.find('[data-testid="task-args"]').exists()).toBe(false)

    const argsEl = rows[2]!.get('[data-testid="task-args"]')
    expect(argsEl.text()).toContain('novel_ids=[8 项]')
    expect(argsEl.text()).toContain('tags=["奇幻","日常"]')
    expect(argsEl.text()).toContain('format_mode=txt')
    wrapper.unmount()
  })
})
