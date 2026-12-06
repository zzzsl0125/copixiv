<script setup lang="ts">
/**
 * 声明式书架顶部工具条（docs/MULTI_SOURCE_DESIGN.md §6.2）。
 *
 * 与 `BatchBar` / `ExclusionBar` 共用 `lib/ui.ts` 栏样式：
 * - `file_upload`：触发上传弹窗（如「Local」）；
 * - `ref_fetch`：粘贴 URL / ID 调用通用 `POST /api/sources/fetch` 任务。
 */
import { computed, ref } from 'vue'
import { Download, Plus } from '@lucide/vue'
import { getApiErrorMessage } from '../../api'
import { sourceApi } from '../../api/sources'
import { useToast } from '../../composables'
import { BAR_SHELL_CLASS, barBtnClass, barContainerClass } from '../../lib/ui'
import type { SourceFetchResponse, SourceShelfDef } from '../../types/sources'
import { getShelfIcon } from '../icons/sourceIcons'

const props = defineProps<{
  shelf: SourceShelfDef
  source: string
  displayName?: string
}>()

const emit = defineEmits<{
  (e: 'upload'): void
  (e: 'fetched', payload: SourceFetchResponse): void
}>()

const toast = useToast()
const refInput = ref('')
const submitting = ref(false)

const shelfIcon = computed(() => getShelfIcon(props.shelf.icon, props.source))
const shelfTitle = computed(() => props.shelf.label || props.displayName || props.source)

const parsedRefs = computed(() =>
  refInput.value
    .split(/[\r\n\s,，]+/)
    .map((item) => item.trim())
    .filter(Boolean),
)

async function handleFetchSubmit() {
  if (submitting.value || parsedRefs.value.length === 0) return
  submitting.value = true
  try {
    const result = await sourceApi.fetchRefs({
      source: props.source,
      refs: parsedRefs.value,
    })
    toast.success(
      `已提交 ${shelfTitle.value} 抓取任务 #${result.task_id}（共 ${result.ref_count} 条）`,
    )
    refInput.value = ''
    emit('fetched', result)
  } catch (err: unknown) {
    toast.error(getApiErrorMessage(err, '提交抓取任务失败'))
  } finally {
    submitting.value = false
  }
}
</script>

<template>
  <div :class="BAR_SHELL_CLASS" data-testid="source-shelf-bar">
    <div :class="barContainerClass()">
      <div class="flex items-center gap-2 sm:gap-3">
        <span class="inline-flex items-center gap-1.5 text-sm font-semibold text-blue-700 shrink-0">
          <component :is="shelfIcon" class="h-4 w-4" />
          {{ shelfTitle }}
        </span>

        <div
          v-if="shelf.intake_action === 'file_upload'"
          class="ml-auto flex items-center gap-2 shrink-0"
        >
          <button
            type="button"
            :class="[barBtnClass('primary'), 'shrink-0 whitespace-nowrap']"
            data-testid="shelf-bar-upload"
            @click="emit('upload')"
          >
            <Plus class="h-4 w-4" />
            {{ shelf.intake_button_text || '上传书籍' }}
          </button>
        </div>

        <form
          v-else-if="shelf.intake_action === 'ref_fetch'"
          class="flex-1 flex items-center gap-2 min-w-0"
          @submit.prevent="void handleFetchSubmit()"
        >
          <textarea
            v-model="refInput"
            rows="1"
            :placeholder="shelf.intake_placeholder || '输入 URL 或 ID（支持换行、空格或逗号分隔）'"
            :disabled="submitting"
            aria-label="抓取引用"
            data-testid="shelf-bar-ref-input"
            class="flex-1 min-w-0 px-2.5 sm:px-3 py-1.5 text-sm leading-5 border border-gray-300 rounded-md resize-none focus:outline-none focus:ring-2 focus:ring-blue-500 focus:border-blue-500 disabled:bg-gray-100"
            @keydown.enter.exact.prevent="void handleFetchSubmit()"
          ></textarea>

          <button
            type="submit"
            :class="[barBtnClass('primary'), 'shrink-0 whitespace-nowrap']"
            :disabled="submitting || parsedRefs.length === 0"
            data-testid="shelf-bar-ref-submit"
            title="整本/系列增量补新章，单篇/单章自动强制重抓"
          >
            <Download class="h-4 w-4" />
            <span class="hidden sm:inline">{{ submitting ? '提交中…' : (shelf.intake_button_text || '抓取') }}{{ !submitting && parsedRefs.length > 1 ? ` (${parsedRefs.length})` : '' }}</span>
            <span class="sm:hidden">{{ submitting ? '提交中' : '抓取' }}{{ !submitting && parsedRefs.length > 1 ? ` (${parsedRefs.length})` : '' }}</span>
          </button>
        </form>
      </div>
    </div>
  </div>
</template>
