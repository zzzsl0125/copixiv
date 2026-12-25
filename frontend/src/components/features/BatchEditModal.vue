<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import BaseModal from '../ui/BaseModal.vue'
import EntityCombobox from './EntityCombobox.vue'
import { getApiErrorMessage, novelApi } from '../../api'
import type { BatchMetadataRequest, BatchMetadataResult, BatchScope } from '../../types'

const props = defineProps<{
  isOpen: boolean
  scope: BatchScope | null
  scopeLabel: string
}>()

const emit = defineEmits<{
  close: []
  success: [payload: BatchMetadataResult]
  error: [message: string]
}>()

const loading = ref(false)
const authorId = ref<number | null>(null)
const seriesId = ref<number | null>(null)
const unlinkAuthor = ref(false)
const unlinkSeries = ref(false)

const preview = ref<BatchMetadataResult | null>(null)
const previewLoading = ref(false)
const previewError = ref<string | null>(null)
let previewSeq = 0

const hasChanges = computed(
  () =>
    unlinkAuthor.value ||
    unlinkSeries.value ||
    authorId.value != null ||
    seriesId.value != null,
)

const confirmDisabled = computed(
  () => !props.scope || !hasChanges.value || loading.value || preview.value?.applicable === 0,
)

const previewText = computed(() => {
  if (previewLoading.value) return '统计中…'
  const result = preview.value
  if (!result) return previewError.value || '统计暂不可用；仍可提交，跳过数以服务端结果为准'
  return (
    `已勾选 ${result.matched} 篇：${result.applicable} 篇可编辑书将被修改，` +
    `${result.skipped} 篇只读/不可编辑书跳过`
  )
})

watch(
  () => props.isOpen,
  (open) => {
    if (!open) return
    authorId.value = null
    seriesId.value = null
    unlinkAuthor.value = false
    unlinkSeries.value = false
    preview.value = null
    previewError.value = null
    void runPreview()
  },
  { immediate: true },
)

watch(
  () => JSON.stringify(props.scope),
  () => {
    if (props.isOpen) void runPreview()
  },
)

async function runPreview() {
  const scope = props.scope
  const seq = ++previewSeq
  preview.value = null
  previewError.value = null
  if (!scope) {
    previewLoading.value = false
    return
  }
  previewLoading.value = true
  try {
    const result = await novelApi.batchMetadata({
      scope,
      apply: false,
    })
    if (seq !== previewSeq) return
    preview.value = result
  } catch (err: unknown) {
    if (seq !== previewSeq) return
    previewError.value = getApiErrorMessage(err, '统计暂不可用；仍可提交，跳过数以服务端结果为准')
  } finally {
    if (seq === previewSeq) previewLoading.value = false
  }
}

function buildPayload(apply: boolean): BatchMetadataRequest | null {
  const scope = props.scope
  if (!scope) return null
  const payload: BatchMetadataRequest = {
    scope,
    apply,
  }
  if (unlinkAuthor.value) payload.author_id = null
  else if (authorId.value != null) payload.author_id = authorId.value
  if (unlinkSeries.value) payload.series_id = null
  else if (seriesId.value != null) payload.series_id = seriesId.value
  return payload
}

async function handleConfirm() {
  const payload = buildPayload(true)
  if (!payload || loading.value || confirmDisabled.value) return
  loading.value = true
  try {
    const result = await novelApi.batchMetadata(payload)
    emit('success', result)
    emit('close')
  } catch (err: unknown) {
    emit('error', getApiErrorMessage(err, '批量编辑失败'))
  } finally {
    loading.value = false
  }
}
</script>

<template>
  <BaseModal
    :is-open="isOpen"
    title="✏️ 批量编辑作者与系列"
    :loading="loading"
    confirm-text="确认修改"
    :confirm-disabled="confirmDisabled"
    @close="emit('close')"
    @confirm="handleConfirm"
  >
    <div class="text-sm text-gray-700 space-y-3" data-testid="batch-edit-modal">
      <p>
        将修改 <b class="text-blue-600">{{ scopeLabel }}</b> 的作者与系列。
      </p>
      <p
        class="text-xs rounded-md px-3 py-2 border"
        :class="
          previewError
            ? 'bg-amber-50 border-amber-200 text-amber-800'
            : 'bg-blue-50 border-blue-200 text-blue-700'
        "
        data-testid="batch-edit-preview"
      >
        {{ previewText }}
      </p>

      <div class="grid gap-x-3 gap-y-4 sm:grid-cols-2">
        <EntityCombobox
          v-model="authorId"
          v-model:unlinked="unlinkAuthor"
          kind="author"
          label="作者"
          placeholder="搜索名称、ID 或外部键…"
          empty-note="留空 = 不修改作者"
          unlink-note="勾选 = 解除作者关联"
          :allow-unlink="true"
          unlink-label="解除作者关联"
          input-test-id="batch-edit-author-input"
          unlink-test-id="batch-edit-author-unlink"
        />

        <EntityCombobox
          v-model="seriesId"
          v-model:unlinked="unlinkSeries"
          kind="series"
          label="系列"
          placeholder="搜索名称、ID 或外部键…"
          empty-note="留空 = 不修改系列"
          unlink-note="勾选 = 解除系列关联，并清掉章节号"
          :allow-unlink="true"
          unlink-label="解除系列关联"
          input-test-id="batch-edit-series-input"
          unlink-test-id="batch-edit-series-unlink"
        />
      </div>
    </div>
  </BaseModal>
</template>
