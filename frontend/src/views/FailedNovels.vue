<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { type InfiniteData, useInfiniteQuery, useQueryClient } from '@tanstack/vue-query'
import { AlertTriangle, ExternalLink, RefreshCw, RotateCcw } from '@lucide/vue'
import type { FailedNovel, FailedNovelListResponse } from '../types'
import { FAILED_NOVELS_PAGE_SIZE, failedNovelApi, getApiErrorMessage, queryKeys } from '../api'
import { useConfirm, useSystem, useToast } from '../composables'
import { useSources } from '../composables/useSources'
import PageHeader from '../components/features/PageHeader.vue'
import EmptyState from '../components/ui/EmptyState.vue'
import ErrorAlert from '../components/ui/ErrorAlert.vue'

defineOptions({ inheritAttrs: false })
defineEmits<{ (e: 'toggle-sidebar'): void }>()

const toast = useToast()
const { confirm } = useConfirm()
const queryClient = useQueryClient()
const { getBadge } = useSources()
const { systemConfig } = useSystem()

const retryingIds = ref<Set<number>>(new Set())
const retryingAll = ref(false)
const resettingAll = ref(false)

const listQuery = useInfiniteQuery({
  queryKey: queryKeys.failedNovels(),
  queryFn: ({ pageParam, signal }) =>
    failedNovelApi.list(pageParam, FAILED_NOVELS_PAGE_SIZE, signal),
  initialPageParam: 0,
  getNextPageParam: (lastPage, allPages) => {
    const loaded = allPages.reduce((sum, p) => sum + p.items.length, 0)
    return loaded < lastPage.total ? loaded : undefined
  },
})

watch(
  () => listQuery.error.value,
  (err) => {
    if (err) toast.error(getApiErrorMessage(err, '加载失败记录失败'))
  },
)

const items = computed<FailedNovel[]>(
  () => listQuery.data.value?.pages.flatMap((p) => p.items) ?? [],
)
const total = computed(() => {
  const pages = listQuery.data.value?.pages
  return pages && pages.length > 0 ? pages[pages.length - 1]!.total : 0
})
const hasMore = computed(() => listQuery.hasNextPage.value)
const loading = computed(() => listQuery.isPending.value)
const loadingMore = computed(() => listQuery.isFetchingNextPage.value)
const loadError = computed(() =>
  listQuery.error.value ? getApiErrorMessage(listQuery.error.value, '加载失败记录失败') : null,
)

const failedTimesCutoff = computed(() => systemConfig.value?.failed_max_retries ?? 3) // 与后端 failed_max_retries 一致：达到后自动跳过
const anyRetrying = computed(() => retryingAll.value || retryingIds.value.size > 0)

const itemKeyLabel = (item: FailedNovel): string =>
  item.source_key || (item.novel_id != null ? String(item.novel_id) : String(item.id))

function sourceBadgeForRow(source: string) {
  const badge = getBadge(source)
  if (badge) return badge
  if (source === 'pixiv') {
    return {
      label: 'Pixiv',
      class: 'bg-blue-100 text-blue-800',
      title: 'Pixiv（source=pixiv）',
    }
  }
  return {
    label: source.toUpperCase(),
    class: 'bg-gray-100 text-gray-700',
    title: `source=${source}`,
  }
}

const formatDate = (dateStr?: string | null): string =>
  dateStr ? new Date(dateStr).toLocaleString() : '—'

function loadMore() {
  if (loading.value || loadingMore.value || !hasMore.value) return
  void listQuery.fetchNextPage()
}

async function resetOne(item: FailedNovel) {
  const label = itemKeyLabel(item)
  const confirmed = await confirm({
    title: '重置失败计数',
    description: `重置 #${label} 的失败计数？记录会保留，下次批量任务会自动重试。`,
    confirmText: '确认重置',
    variant: 'default',
  })
  if (!confirmed) return
  try {
    await failedNovelApi.resetCount(item.id)
    toast.success(`已重置 #${label} 的失败计数`)
    queryClient.setQueryData<InfiniteData<FailedNovelListResponse>>(
      queryKeys.failedNovels(),
      (old) => {
        if (!old) return old
        return {
          ...old,
          pages: old.pages.map((p) => ({
            ...p,
            items: p.items.map((row) =>
              row.id === item.id ? { ...row, failed_times: 0 } : row,
            ),
          })),
        }
      },
    )
  } catch (err) {
    toast.error(getApiErrorMessage(err, '重置失败'))
  }
}

async function retryOne(item: FailedNovel) {
  if (anyRetrying.value) return
  const label = itemKeyLabel(item)
  retryingIds.value = new Set([item.id])
  try {
    const { task_id } = await failedNovelApi.retry([item.id])
    toast.success(`已入队重试 #${label}（任务 #${task_id}，可在任务管理查看进度）`)
  } catch (err) {
    toast.error(getApiErrorMessage(err, '入队重试失败'))
  } finally {
    retryingIds.value = new Set()
  }
}

async function retryAll() {
  if (anyRetrying.value || total.value === 0) return
  const confirmed = await confirm({
    title: '全部重试',
    description: `入队重试全部 ${total.value} 条失败记录？（所有失败项，不只当前页）`,
    confirmText: '确认重试',
    variant: 'default',
  })
  if (!confirmed) return
  retryingAll.value = true
  try {
    const { task_id, matched } = await failedNovelApi.retryAll()
    toast.success(`已入队重试 ${matched} 条记录（任务 #${task_id}，可在任务管理查看进度）`)
  } catch (err) {
    toast.error(getApiErrorMessage(err, '入队重试失败'))
  } finally {
    retryingAll.value = false
  }
}

async function resetAll() {
  if (resettingAll.value) return
  const confirmed = await confirm({
    title: '全部重置计数',
    description: `重置全部 ${total.value} 条失败记录的计数？（记录保留，全部解封，下次批量任务自动重试）`,
    confirmText: '确认重置',
    variant: 'danger',
  })
  if (!confirmed) return
  resettingAll.value = true
  try {
    await failedNovelApi.resetAll()
    toast.success('已重置全部失败计数')
    queryClient.setQueryData<InfiniteData<FailedNovelListResponse>>(
      queryKeys.failedNovels(),
      (old) => {
        if (!old) return old
        return {
          ...old,
          pages: old.pages.map((p) => ({
            ...p,
            items: p.items.map((row) => ({ ...row, failed_times: 0 })),
          })),
        }
      },
    )
  } catch (err) {
    toast.error(getApiErrorMessage(err, '重置失败'))
  } finally {
    resettingAll.value = false
  }
}
</script>

<template>
  <div class="min-h-screen bg-gray-50">
    <PageHeader title="失败记录" @toggle-sidebar="$emit('toggle-sidebar')" />

    <div class="max-w-7xl mx-auto px-4 sm:px-6 lg:px-8 py-6">
      <div class="flex flex-wrap items-center justify-between gap-3 mb-4">
        <p class="text-sm text-gray-600">
          共 <span class="font-medium">{{ total }}</span> 条失败记录 ·
          失败 <span class="font-medium">{{ failedTimesCutoff }}</span> 次以上的记录会被自动跳过，重置计数后解封（记录保留）
        </p>
        <div class="flex gap-2">
          <button
            class="inline-flex items-center px-3 py-1.5 text-sm font-medium rounded-md border border-gray-300 text-gray-700 hover:bg-gray-50 disabled:opacity-50 disabled:cursor-not-allowed cursor-pointer"
            :disabled="anyRetrying || total === 0"
            @click="retryAll"
          >
            <RefreshCw class="mr-1.5 h-4 w-4" />
            {{ retryingAll ? '入队中…' : '全部重试' }}
          </button>
          <button
            class="inline-flex items-center px-3 py-1.5 text-sm font-medium rounded-md border border-gray-300 text-gray-700 hover:bg-gray-50 disabled:opacity-50 disabled:cursor-not-allowed cursor-pointer"
            :disabled="resettingAll || total === 0"
            @click="resetAll"
          >
            <RotateCcw class="mr-1.5 h-4 w-4" />
            {{ resettingAll ? '重置中…' : '全部重置计数' }}
          </button>
        </div>
      </div>

      <ErrorAlert :message="loadError" :retryable="true" @retry="void listQuery.refetch()" />

      <EmptyState
        v-if="!loading && items.length === 0"
        title="暂无失败记录"
        description="当前没有下载失败的小说记录"
      />

      <div v-else class="bg-white rounded-lg shadow overflow-hidden border border-gray-200">
        <div class="overflow-x-auto">
          <table class="min-w-full divide-y divide-gray-200">
            <thead class="bg-gray-50">
              <tr>
                <th scope="col" class="px-6 py-3 text-left text-xs font-medium text-gray-500 uppercase tracking-wider">
                  小说
                </th>
                <th scope="col" class="px-6 py-3 text-left text-xs font-medium text-gray-500 uppercase tracking-wider">
                  失败次数
                </th>
                <th scope="col" class="px-6 py-3 text-left text-xs font-medium text-gray-500 uppercase tracking-wider">
                  最近失败时间
                </th>
                <th scope="col" class="px-6 py-3 text-left text-xs font-medium text-gray-500 uppercase tracking-wider">
                  错误原因
                </th>
                <th scope="col" class="px-6 py-3 text-right text-xs font-medium text-gray-500 uppercase tracking-wider">
                  操作
                </th>
              </tr>
            </thead>
            <tbody v-if="loading && items.length === 0" class="bg-white">
              <tr>
                <td colspan="5" class="px-6 py-12 text-center text-gray-500">
                  <div class="flex flex-col items-center justify-center">
                    <RefreshCw class="w-6 h-6 animate-spin text-blue-500 mb-2" />
                    <span>加载中...</span>
                  </div>
                </td>
              </tr>
            </tbody>
            <tbody v-else class="bg-white divide-y divide-gray-200">
              <tr
                v-for="item in items"
                :key="item.id"
                :data-testid="`failed-row-${item.id}`"
                class="hover:bg-gray-50"
              >
                <td class="px-6 py-4">
                  <div class="flex items-start gap-2 flex-wrap">
                    <span
                      class="inline-flex items-center px-1.5 py-0.5 rounded text-[10px] font-bold shrink-0 mt-0.5"
                      :class="sourceBadgeForRow(item.source).class"
                      :title="sourceBadgeForRow(item.source).title"
                      :data-testid="`failed-source-badge-${item.id}`"
                    >
                      {{ sourceBadgeForRow(item.source).label }}
                    </span>
                    <a
                      v-if="item.external_url"
                      :href="item.external_url"
                      target="_blank"
                      rel="noopener noreferrer"
                      class="inline-flex items-center text-sm font-medium text-blue-600 hover:text-blue-800 shrink-0"
                      :title="`#${itemKeyLabel(item)} · 在原站打开`"
                    >
                      #{{ itemKeyLabel(item) }}
                      <ExternalLink class="ml-1 h-3.5 w-3.5" />
                    </a>
                    <span
                      v-else
                      class="inline-flex items-center text-sm font-medium text-gray-600 shrink-0"
                    >
                      #{{ itemKeyLabel(item) }}
                    </span>
                    <span class="text-sm text-gray-800 break-all" :title="item.title ?? undefined">
                      {{ item.title || '（无标题记录）' }}
                    </span>
                  </div>
                </td>
                <td class="px-6 py-4 whitespace-nowrap">
                  <span
                    class="inline-flex items-center px-2 py-0.5 rounded-full text-xs font-medium"
                    :class="item.failed_times >= failedTimesCutoff ? 'bg-red-100 text-red-700' : 'bg-gray-100 text-gray-600'"
                  >
                    <AlertTriangle v-if="item.failed_times >= failedTimesCutoff" class="mr-1 h-3 w-3" />
                    {{ item.failed_times }}
                  </span>
                </td>
                <td class="px-6 py-4 text-sm text-gray-500 whitespace-nowrap" :title="item.last_failed_at ?? undefined">
                  {{ formatDate(item.last_failed_at) }}
                </td>
                <td class="px-6 py-4 text-sm text-gray-500 max-w-md">
                  <span class="block truncate" :title="item.error_message ?? undefined">
                    {{ item.error_message || '—' }}
                  </span>
                </td>
                <td class="px-6 py-4 whitespace-nowrap text-right">
                  <div class="flex justify-end gap-2">
                    <button
                      class="inline-flex items-center px-2.5 py-1 text-xs font-medium rounded-md border border-gray-300 text-gray-700 hover:bg-gray-50 disabled:opacity-50 disabled:cursor-not-allowed cursor-pointer"
                      :disabled="anyRetrying"
                      :data-testid="`failed-retry-${item.id}`"
                      @click="retryOne(item)"
                    >
                      <RefreshCw
                        class="mr-1 h-3.5 w-3.5"
                        :class="{ 'animate-spin': retryingIds.has(item.id) }"
                      />
                      重试
                    </button>
                    <button
                      class="inline-flex items-center px-2.5 py-1 text-xs font-medium rounded-md border border-gray-300 text-gray-700 hover:bg-gray-50 cursor-pointer"
                      :data-testid="`failed-reset-${item.id}`"
                      @click="resetOne(item)"
                    >
                      <RotateCcw class="mr-1 h-3.5 w-3.5" />
                      重置计数
                    </button>
                  </div>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <div v-if="hasMore" class="border-t border-gray-200 px-4 py-3 text-center">
          <button
            class="inline-flex items-center px-4 py-2 text-sm font-medium rounded-md border border-gray-300 text-gray-700 hover:bg-gray-50 disabled:opacity-50 cursor-pointer"
            :disabled="loadingMore"
            @click="loadMore"
          >
            <RefreshCw class="mr-1.5 h-4 w-4" :class="{ 'animate-spin': loadingMore }" />
            {{ loadingMore ? '加载中…' : `加载更多（已显示 ${items.length} / ${total}）` }}
          </button>
        </div>
      </div>
    </div>
  </div>
</template>
