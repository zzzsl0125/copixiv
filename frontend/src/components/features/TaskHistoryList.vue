<script setup lang="ts">
import { computed, ref } from 'vue'
import { Ban, CheckCircle, Clock, Download, FileText, RefreshCw, XCircle } from '@lucide/vue'
import LoadMore from './LoadMore.vue'
import LogViewer from './LogViewer.vue'
import SlideOverDrawer from '../ui/SlideOverDrawer.vue'
import { getApiErrorMessage, isAbortError, novelApi, taskApi } from '../../api'
import { downloadUrl } from '../../lib/utils'
import type { TaskHistory } from '../../types'

const props = defineProps<{
  history: TaskHistory[]
  loading: boolean
  hasMore: boolean
  cancellingIds?: ReadonlySet<number>
}>()

const emit = defineEmits<{
  loadMore: []
  cancel: [taskId: number]
}>()

interface TaskHistoryRow {
  item: TaskHistory
  isExport: boolean
  progressText: string
  summaryText: string
  argsText: string
  startTimeText: string
  newNovelsCount: number | null
  newNovelTitles: string[]
}

const COMPACT_ARRAY_THRESHOLD = 5

const drawerOpen = ref(false)
const drawerMode = ref<'log' | 'titles'>('log')
const drawerContent = ref('')
const logLoading = ref(false)
let logRequestSeq = 0
let logAbortController: AbortController | null = null
const drawerTitle = computed(() =>
  drawerMode.value === 'log' ? '执行日志' : '新增小说清单',
)
const drawerLogTitle = computed(() =>
  drawerMode.value === 'log' ? 'Log Output' : 'Novel Titles',
)

const isExportTask = (item: TaskHistory): boolean => item.task_func === 'batch_export'

const progressText = (item: TaskHistory): string =>
  typeof item.progress === 'string' && item.progress ? item.progress : ''

const summaryText = (item: TaskHistory): string =>
  typeof item.result?.summary === 'string' && item.result.summary ? item.result.summary : ''

const newNovelsCount = (item: TaskHistory): number | null =>
  typeof item.result?.new_novels_count === 'number' ? item.result.new_novels_count : null

const newNovelTitles = (item: TaskHistory): string[] =>
  Array.isArray(item.result?.new_novel_titles)
    ? (item.result.new_novel_titles as string[])
    : []

const formatArgValue = (value: unknown): string => {
  if (Array.isArray(value)) {
    return value.length > COMPACT_ARRAY_THRESHOLD
      ? `[${value.length} 项]`
      : JSON.stringify(value)
  }
  if (value === null) return 'null'
  if (value === undefined) return 'undefined'
  if (typeof value === 'string') return value === '' ? '""' : value
  if (typeof value === 'object') return JSON.stringify(value)
  return String(value)
}

const formatArgsText = (args: TaskHistory['arguments']): string => {
  if (!args || typeof args !== 'object') return ''
  const entries = Object.entries(args)
  if (entries.length === 0) return ''
  return entries.map(([key, val]) => `${key}=${formatArgValue(val)}`).join(', ')
}

const formatDate = (dateStr?: string | null): string =>
  dateStr ? new Date(dateStr).toLocaleString() : '-'

const rows = computed<TaskHistoryRow[]>(() =>
  props.history.map((item) => ({
    item,
    isExport: isExportTask(item),
    progressText: progressText(item),
    summaryText: summaryText(item),
    argsText: formatArgsText(item.arguments),
    startTimeText: formatDate(item.start_time),
    newNovelsCount: newNovelsCount(item),
    newNovelTitles: newNovelTitles(item),
  })),
)

const handleDownloadExport = (item: TaskHistory) => {
  downloadUrl(novelApi.exportDownloadUrl(item.id))
}

const cancelPendingLogRequest = () => {
  logAbortController?.abort()
  logAbortController = null
}

const closeDrawer = () => {
  logRequestSeq += 1
  cancelPendingLogRequest()
  logLoading.value = false
  drawerOpen.value = false
}

const showLog = async (item: TaskHistory) => {
  const seq = ++logRequestSeq
  cancelPendingLogRequest()
  drawerMode.value = 'log'
  drawerOpen.value = true
  drawerContent.value = ''
  if (!item.has_log) {
    logLoading.value = false
    drawerContent.value = '无输出日志'
    return
  }
  const controller = new AbortController()
  logAbortController = controller
  logLoading.value = true
  try {
    const data = await taskApi.getTaskLog(item.id, controller.signal)
    if (seq !== logRequestSeq) return
    drawerContent.value = data.log || '无输出日志'
  } catch (err) {
    if (seq !== logRequestSeq || isAbortError(err)) return
    drawerContent.value = `日志获取失败: ${getApiErrorMessage(err, '未知错误')}`
  } finally {
    if (seq === logRequestSeq) {
      logLoading.value = false
      logAbortController = null
    }
  }
}

const showTitles = (titles: string[]) => {
  logRequestSeq += 1
  cancelPendingLogRequest()
  logLoading.value = false
  drawerMode.value = 'titles'
  drawerContent.value = titles.join('\n')
  drawerOpen.value = true
}

const statusIs = (status: string, ...names: string[]) =>
  names.includes(status.toLowerCase())
</script>

<template>
  <div>
    <div class="bg-white rounded-lg shadow overflow-hidden border border-gray-200">
      <ul class="divide-y divide-gray-200">
        <li v-if="loading && history.length === 0" class="px-6 py-12 text-center text-gray-500">
          <RefreshCw class="w-6 h-6 animate-spin mx-auto text-blue-500 mb-2" /> 加载中...
        </li>
        <li v-else-if="history.length === 0" class="px-6 py-12 text-center text-gray-500">暂无历史记录</li>
        <li v-for="row in rows" :key="row.item.id" class="px-6 py-4 hover:bg-gray-50">
          <div class="flex items-center justify-between w-full">
            <div class="flex items-center min-w-0 flex-1">
              <div class="shrink-0 mr-4">
                <div v-if="statusIs(row.item.status, 'success')" class="text-green-500"><CheckCircle class="w-8 h-8" /></div>
                <div v-else-if="statusIs(row.item.status, 'failed')" class="text-red-500"><XCircle class="w-8 h-8" /></div>
                <div v-else-if="statusIs(row.item.status, 'running')" class="text-blue-500 animate-spin"><RefreshCw class="w-8 h-8" /></div>
                <div v-else-if="statusIs(row.item.status, 'pending')" class="text-yellow-500"><Clock class="w-8 h-8" /></div>
                <div v-else-if="statusIs(row.item.status, 'cancelled')" class="text-gray-400"><Ban class="w-8 h-8" /></div>
                <div v-else class="text-gray-400"><Clock class="w-8 h-8" /></div>
              </div>
              <div class="min-w-0 flex-1 ml-4 grid grid-cols-1 sm:grid-cols-3 gap-2 sm:gap-4 items-center">
                <div class="col-span-1 min-w-0">
                  <p class="text-sm font-medium text-gray-900 truncate">{{ row.item.name }}</p>
                  <p
                    v-if="statusIs(row.item.status, 'running', 'pending') && row.progressText"
                    class="text-xs text-blue-600 mt-1 truncate"
                    :title="row.progressText"
                    data-testid="task-progress"
                  >
                    {{ row.progressText }}
                  </p>
                  <p
                    v-else-if="row.summaryText"
                    class="text-xs mt-1 truncate"
                    :class="statusIs(row.item.status, 'failed') ? 'text-red-600 font-medium' : 'text-gray-600'"
                    :title="row.summaryText"
                    data-testid="task-summary"
                  >
                    {{ row.summaryText }}
                  </p>
                  <p
                    v-if="row.argsText"
                    class="text-[11px] text-gray-400 mt-0.5 font-mono truncate max-w-lg"
                    :title="row.argsText"
                    data-testid="task-args"
                  >
                    {{ row.argsText }}
                  </p>
                </div>
                <div class="col-span-1 text-xs text-gray-500 flex flex-col justify-center">
                  <span>开始: {{ row.startTimeText }}</span>
                  <span v-if="row.newNovelsCount !== null" class="text-green-600 font-medium mt-0.5">
                    新增小说: {{ row.newNovelsCount }}
                  </span>
                  <span v-if="typeof row.item.duration === 'number'" class="mt-0.5">耗时: {{ row.item.duration.toFixed(2) }}s</span>
                </div>
                <div class="col-span-1 flex items-center justify-start sm:justify-end">
                  <div class="w-auto sm:w-56 flex flex-wrap gap-2 sm:flex-nowrap justify-start sm:justify-end">
                    <button
                      v-if="statusIs(row.item.status, 'pending', 'running')"
                      :disabled="cancellingIds?.has(row.item.id)"
                      @click="emit('cancel', row.item.id)"
                      class="inline-flex items-center px-2.5 py-1.5 border border-red-300 shadow-sm text-xs font-medium rounded text-red-700 bg-red-50 hover:bg-red-100 focus:outline-none transition-colors disabled:opacity-50 cursor-pointer"
                    >
                      <Ban class="w-3.5 h-3.5 mr-1" />
                      {{ cancellingIds?.has(row.item.id) ? '取消中…' : '取消' }}
                    </button>
                    <button
                      v-if="row.isExport && statusIs(row.item.status, 'success')"
                      @click="handleDownloadExport(row.item)"
                      class="inline-flex items-center px-2.5 py-1.5 border border-blue-300 shadow-sm text-xs font-medium rounded text-blue-700 bg-blue-50 hover:bg-blue-100 focus:outline-none transition-colors cursor-pointer"
                    >
                      <Download class="w-3.5 h-3.5 mr-1" />
                      下载
                    </button>
                    <button
                      v-if="row.newNovelTitles.length > 0"
                      @click="showTitles(row.newNovelTitles)"
                      class="inline-flex items-center px-2.5 py-1.5 border border-gray-300 shadow-sm text-xs font-medium rounded text-gray-700 bg-white hover:bg-gray-50 focus:outline-none transition-colors cursor-pointer"
                    >
                      <FileText class="w-3.5 h-3.5 mr-1" /> 清单
                    </button>
                    <button
                      v-if="row.item.has_log || statusIs(row.item.status, 'failed')"
                      @click="showLog(row.item)"
                      class="inline-flex items-center px-2.5 py-1.5 border border-gray-300 shadow-sm text-xs font-medium rounded text-gray-700 bg-white hover:bg-gray-50 focus:outline-none transition-colors cursor-pointer"
                    >
                      <FileText class="w-3.5 h-3.5 mr-1" /> 日志
                    </button>
                  </div>
                </div>
              </div>
            </div>
          </div>
        </li>
      </ul>
    </div>

    <LoadMore :loading="loading" :no-more-data="!hasMore" :has-data="history.length > 0" @load-more="emit('loadMore')" />

    <SlideOverDrawer :open="drawerOpen" :title="drawerTitle" @close="closeDrawer">
      <div
        v-if="logLoading"
        data-testid="task-log-loading"
        class="py-10 flex flex-col items-center justify-center text-sm text-gray-500"
      >
        <RefreshCw class="w-5 h-5 animate-spin text-blue-500 mb-2" />
        <span>正在加载日志...</span>
      </div>
      <LogViewer v-else :log="drawerContent" :title="drawerLogTitle" />
    </SlideOverDrawer>
  </div>
</template>
