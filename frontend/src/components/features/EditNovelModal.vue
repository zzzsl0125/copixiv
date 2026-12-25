<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import BaseModal from '../ui/BaseModal.vue'
import FormField from '../ui/FormField.vue'
import SourceBadge from '../ui/SourceBadge.vue'
import EntityCombobox from './EntityCombobox.vue'
import TagChipInput from './TagChipInput.vue'
import { getApiErrorMessage, novelApi } from '../../api'
import { useConfirm } from '../../composables'
import { formatLocalDate } from '../../lib/utils'
import type { Novel, NovelUpdatePayload, SeriesUpdatePayload } from '../../types'

export interface NovelDeletedPayload {
  id: number
  isSeries: boolean
  seriesId: number | null
}

const props = defineProps<{
  isOpen: boolean
  novel: Novel | null
}>()

const emit = defineEmits<{
  close: []
  updated: [novel: Novel]
  deleted: [payload: NovelDeletedPayload]
  error: [message: string]
}>()

const { confirm } = useConfirm()

const MAX_TITLE = 300
const MAX_TAGS = 50
const MAX_TAG_LENGTH = 100

const loading = ref(false)
const syncing = ref(false)
const replacing = ref(false)
const unlocking = ref(false)
const deleting = ref(false)
const replaceInputRef = ref<HTMLInputElement | null>(null)
const title = ref('')
const authorId = ref<number | null>(null)
const authorName = ref<string | null>(null)
const seriesId = ref<number | null>(null)
const seriesName = ref<string | null>(null)
const seriesIndex = ref('')
const tags = ref<string[]>([])
const createTime = ref('')
const tagInputRef = ref<InstanceType<typeof TagChipInput> | null>(null)

const canSync = computed(() => Boolean(props.novel?.can_sync))
const isSeries = computed(() => Boolean(props.novel?.is_series && props.novel?.series_id != null))

function canEdit(field: keyof NovelUpdatePayload): boolean {
  return props.novel?.editable_fields?.includes(field) ?? false
}

const indexNumber = computed<number | null | undefined>(() => {
  const raw = seriesIndex.value.trim()
  if (!raw) return null
  if (!/^\d+$/.test(raw)) return undefined
  const parsed = Number(raw)
  return parsed > 0 ? parsed : undefined
})

function loadFrom(novel: Novel | null) {
  title.value =
    novel?.is_series && novel?.series_name ? novel.series_name : (novel?.title ?? '')
  authorId.value = novel?.author_id ?? null
  authorName.value = novel?.author_name ?? null
  seriesId.value = novel?.series_id ?? null
  seriesName.value = novel?.series_name ?? null
  seriesIndex.value = novel?.series_index != null ? String(novel.series_index) : ''
  tags.value = [...(novel?.tags ?? [])]
  createTime.value = formatLocalDate(novel?.create_time)
  tagInputRef.value?.reset()
}

watch(
  () => props.isOpen,
  (open) => {
    if (open) loadFrom(props.novel)
  },
  { immediate: true },
)

const validationError = computed<string | null>(() => {
  if (canEdit('title')) {
    if (!title.value.trim()) return '标题不能为空'
    if (title.value.trim().length > MAX_TITLE) return `标题过长（最多 ${MAX_TITLE} 字）`
  }
  if (!isSeries.value && canEdit('series_index') && indexNumber.value === undefined) {
    return '章节号必须是正整数'
  }
  if (canEdit('tags') && tags.value.length > MAX_TAGS) return `标签过多（最多 ${MAX_TAGS} 个）`
  if (canEdit('tags') && tags.value.some((tag) => tag.length > MAX_TAG_LENGTH)) {
    return `单个标签最多 ${MAX_TAG_LENGTH} 字`
  }
  return null
})

function buildSeriesPayload(): SeriesUpdatePayload {
  const novel = props.novel
  const payload: SeriesUpdatePayload = {}
  if (!novel) return payload

  if (canEdit('title')) {
    const nextTitle = title.value.trim()
    const prevTitle = novel.series_name || novel.title
    if (nextTitle !== prevTitle) payload.title = nextTitle
  }

  if (canEdit('author_id') && authorId.value !== (novel.author_id ?? null)) {
    payload.author_id = authorId.value
  }

  if (canEdit('tags')) {
    const nextTags = [...tags.value].sort()
    const prevTags = [...(novel.tags ?? [])].sort()
    if (nextTags.join('\u0000') !== prevTags.join('\u0000')) payload.tags = tags.value
  }

  return payload
}

function buildPayload(): NovelUpdatePayload {
  const novel = props.novel
  const payload: NovelUpdatePayload = {}
  if (!novel) return payload

  if (canEdit('title')) {
    const nextTitle = title.value.trim()
    if (nextTitle !== novel.title) payload.title = nextTitle
  }

  if (canEdit('series_id') && seriesId.value !== (novel.series_id ?? null)) {
    payload.series_id = seriesId.value
  }

  if (canEdit('author_id') && authorId.value !== (novel.author_id ?? null)) {
    payload.author_id = authorId.value
  }

  if (canEdit('series_index')) {
    const nextIndex = indexNumber.value ?? null
    if (nextIndex !== (novel.series_index ?? null)) payload.series_index = nextIndex
  }

  if (canEdit('tags')) {
    const nextTags = [...tags.value].sort()
    const prevTags = [...(novel.tags ?? [])].sort()
    if (nextTags.join('\u0000') !== prevTags.join('\u0000')) payload.tags = tags.value
  }

  if (canEdit('create_time')) {
    const nextDate = createTime.value.trim()
    if (nextDate && nextDate !== formatLocalDate(novel.create_time)) {
      payload.create_time = nextDate
    }
  }

  return payload
}

const hasChanges = computed(
  () =>
    Object.keys(isSeries.value ? buildSeriesPayload() : buildPayload()).length > 0 ||
    (tagInputRef.value?.hasDraft ?? false),
)
const busy = computed(
  () => loading.value || syncing.value || replacing.value || unlocking.value || deleting.value,
)
const confirmDisabled = computed(
  () => !!validationError.value || !hasChanges.value || busy.value,
)

async function handleConfirm() {
  const novel = props.novel
  if (!novel || busy.value) return
  tagInputRef.value?.flush()
  if (confirmDisabled.value) return

  loading.value = true
  try {
    const updated =
      isSeries.value && novel.series_id != null
        ? await novelApi.updateSeries(novel.series_id, buildSeriesPayload())
        : await novelApi.updateNovel(novel.id, buildPayload())
    emit('updated', updated)
    emit('close')
  } catch (err: unknown) {
    emit('error', getApiErrorMessage(err, '保存失败'))
  } finally {
    loading.value = false
  }
}

async function handleSync() {
  const novel = props.novel
  if (!novel || !canSync.value || busy.value) return

  syncing.value = true
  try {
    const updated =
      isSeries.value && novel.series_id != null
        ? await novelApi.syncSeries(novel.series_id)
        : await novelApi.syncNovel(novel.id)
    loadFrom(updated)
    emit('updated', updated)
  } catch (err: unknown) {
    emit('error', getApiErrorMessage(err, '同步失败'))
  } finally {
    syncing.value = false
  }
}

function triggerReplaceFile() {
  if (busy.value) return
  replaceInputRef.value?.click()
}

async function handleReplaceFileChange(event: Event) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  input.value = ''
  const novel = props.novel
  if (!file || !novel || isSeries.value || busy.value) return

  replacing.value = true
  try {
    const updated = await novelApi.replaceNovelContent(novel.id, file)
    loadFrom(updated)
    emit('updated', updated)
  } catch (err: unknown) {
    emit('error', getApiErrorMessage(err, '替换正文失败'))
  } finally {
    replacing.value = false
  }
}

async function handleUnlockBody() {
  const novel = props.novel
  if (!novel || isSeries.value || !novel.body_locked || busy.value) return

  unlocking.value = true
  try {
    const updated = await novelApi.unlockNovelBody(novel.id)
    loadFrom(updated)
    emit('updated', updated)
  } catch (err: unknown) {
    emit('error', getApiErrorMessage(err, '解除锁定失败'))
  } finally {
    unlocking.value = false
  }
}

async function handleDelete() {
  const novel = props.novel
  if (!novel || busy.value) return

  const seriesMode = isSeries.value && novel.series_id != null
  const confirmed = await confirm(
    seriesMode
      ? {
          title: '删除系列',
          description: `确定要删除整个系列《${novel.series_name || novel.title}》（共 ${novel.chapter_count ?? 1} 章）吗？\n删除操作不可撤销：所有章节记录与本地文件都将被移除。`,
          confirmText: '确认删除',
          variant: 'danger',
        }
      : {
          title: '删除小说',
          description: `确定要删除小说《${novel.title}》吗？\n删除操作不可撤销：小说记录与本地文件都将被移除。`,
          confirmText: '确认删除',
          variant: 'danger',
        },
  )
  if (!confirmed) return

  deleting.value = true
  try {
    if (seriesMode && novel.series_id != null) {
      await novelApi.deleteSeries(novel.series_id)
    } else {
      await novelApi.deleteNovel(novel.id)
    }
    emit('deleted', {
      id: novel.id,
      isSeries: seriesMode,
      seriesId: seriesMode ? (novel.series_id ?? null) : null,
    })
    emit('close')
  } catch (err: unknown) {
    emit('error', getApiErrorMessage(err, '删除失败'))
  } finally {
    deleting.value = false
  }
}
</script>

<template>
  <BaseModal
    :is-open="isOpen"
    :title="isSeries ? '编辑系列信息' : '编辑书籍信息'"
    :loading="loading"
    confirm-text="保存"
    :confirm-disabled="confirmDisabled"
    @close="emit('close')"
    @confirm="handleConfirm"
  >
    <div v-if="novel" class="space-y-4 text-sm text-gray-700">
      <div class="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-gray-500">
        <SourceBadge :source="novel.source" variant="list" test-id="edit-source-badge" />
        <template v-if="isSeries">
          <span>系列 #{{ novel.series_id }}</span>
          <span>共 {{ novel.chapter_count ?? 1 }} 章</span>
        </template>
        <span v-else>#{{ novel.id }}</span>
        <span title="喜爱">❤️ {{ novel.like }}</span>
        <span title="浏览">👁 {{ novel.view }}</span>
        <span title="字数">📝 {{ novel.text }}</span>
      </div>

      <FormField label="标题">
        <template #default="{ id }">
          <input
            :id="id"
            v-model="title"
            type="text"
            :disabled="!canEdit('title')"
            data-testid="edit-title"
            class="mt-1 block w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500 sm:text-sm disabled:bg-gray-100 disabled:text-gray-500 disabled:cursor-not-allowed"
          />
        </template>
      </FormField>

      <EntityCombobox
        v-model="authorId"
        kind="author"
        label="作者"
        :initial-name="authorName"
        :disabled="!canEdit('author_id')"
        placeholder="搜索作者名、ID 或 Pixiv UID…"
        empty-note="未关联作者（可搜索、新建本地作者或导入 Pixiv UID）"
        input-test-id="edit-author-id"
        @selected-name="authorName = $event"
      />

      <div v-if="!isSeries" class="flex gap-3">
        <EntityCombobox
          v-model="seriesId"
          kind="series"
          label="系列"
          :initial-name="seriesName"
          :disabled="!canEdit('series_id')"
          placeholder="搜索系列名、ID 或 Pixiv 系列 ID…"
          empty-note="未关联系列"
          input-test-id="edit-series-id"
          class="flex-1 min-w-0"
          @selected-name="seriesName = $event"
        />

        <FormField label="章节号" class="w-24 shrink-0">
          <template #default="{ id }">
            <input
              :id="id"
              v-model="seriesIndex"
              type="text"
              inputmode="numeric"
              placeholder="—"
              :disabled="!canEdit('series_index')"
              data-testid="edit-series-index"
              class="mt-1 block w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500 sm:text-sm disabled:bg-gray-100 disabled:text-gray-500 disabled:cursor-not-allowed"
            />
          </template>
        </FormField>
      </div>

      <TagChipInput
        ref="tagInputRef"
        v-model="tags"
        label="标签"
        mode="chips"
        :disabled="!canEdit('tags')"
        placeholder="输入标签后回车添加（可用逗号、/、# 等分隔多个，支持含空格标签）"
        input-test-id="edit-tag-input"
        tags-test-id="edit-tags"
        tag-remove-test-id-prefix="edit-tag-remove-"
      />

      <FormField v-if="!isSeries" label="发布日期">
        <template #default="{ id }">
          <input
            :id="id"
            v-model="createTime"
            type="date"
            :disabled="!canEdit('create_time')"
            data-testid="edit-date"
            class="mt-1 block w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500 sm:text-sm disabled:bg-gray-100 disabled:text-gray-500 disabled:cursor-not-allowed"
          />
        </template>
      </FormField>

      <div
        v-if="!isSeries"
        class="pt-2 border-t border-gray-100 flex flex-wrap items-center justify-between gap-2"
        data-testid="edit-body-replace-section"
      >
        <div class="flex items-center gap-2 text-xs text-gray-500">
          <span class="font-medium text-gray-700">正文文件</span>
          <span
            v-if="novel.body_locked"
            class="inline-flex items-center px-1.5 py-0.5 rounded bg-emerald-50 text-emerald-700 border border-emerald-200 font-medium"
            data-testid="edit-body-locked-badge"
          >
            已锁定本地全本
          </span>
        </div>

        <div class="flex items-center gap-2">
          <input
            ref="replaceInputRef"
            type="file"
            accept=".txt,.epub"
            class="hidden"
            data-testid="edit-replace-file-input"
            @change="handleReplaceFileChange"
          />
          <button
            v-if="novel.body_locked"
            type="button"
            :disabled="busy"
            data-testid="edit-unlock-body"
            class="px-2.5 py-1 text-xs rounded-md border border-gray-300 text-gray-600 hover:bg-gray-50 disabled:opacity-50 disabled:cursor-not-allowed cursor-pointer"
            @click="handleUnlockBody"
          >
            {{ unlocking ? '解锁中…' : '解除锁定' }}
          </button>
          <button
            type="button"
            :disabled="busy"
            data-testid="edit-replace-body"
            class="px-2.5 py-1 text-xs rounded-md border border-blue-200 bg-blue-50 text-blue-700 hover:bg-blue-100 disabled:opacity-50 disabled:cursor-not-allowed cursor-pointer"
            @click="triggerReplaceFile"
          >
            {{ replacing ? '替换中…' : '替换正文 (TXT/EPUB)' }}
          </button>
        </div>
      </div>

      <p v-if="validationError" class="text-xs text-red-600" data-testid="edit-validation-error">
        {{ validationError }}
      </p>
    </div>

    <template #extra-buttons>
      <button
        v-if="canSync"
        type="button"
        :disabled="busy"
        data-testid="edit-sync"
        class="mt-3 w-full inline-flex justify-center items-center gap-1 rounded-md border border-gray-300 shadow-sm px-4 py-2 bg-white text-base font-medium text-gray-700 hover:bg-gray-50 focus:outline-none focus:ring-2 focus:ring-offset-2 focus:ring-blue-500 sm:mt-0 sm:ml-3 sm:w-auto sm:text-sm disabled:opacity-50 disabled:cursor-not-allowed transition-colors cursor-pointer"
        @click="handleSync"
      >
        <span
          v-if="syncing"
          class="inline-block h-3.5 w-3.5 animate-spin rounded-full border-2 border-gray-300 border-t-gray-600"
          aria-hidden="true"
        ></span>
        {{ syncing ? '同步中…' : '同步' }}
      </button>

      <button
        type="button"
        :disabled="busy"
        data-testid="edit-delete"
        class="mt-3 w-full inline-flex justify-center items-center gap-1 rounded-md border border-red-200 shadow-sm px-4 py-2 bg-red-50 text-base font-medium text-red-600 hover:bg-red-100 hover:text-red-700 focus:outline-none focus:ring-2 focus:ring-offset-2 focus:ring-red-500 sm:mt-0 sm:w-auto sm:text-sm disabled:opacity-50 disabled:cursor-not-allowed transition-colors cursor-pointer"
        @click="handleDelete"
      >
        <span
          v-if="deleting"
          class="inline-block h-3.5 w-3.5 animate-spin rounded-full border-2 border-red-300 border-t-red-600"
          aria-hidden="true"
        ></span>
        {{ deleting ? '删除中…' : '删除' }}
      </button>
    </template>
  </BaseModal>
</template>
