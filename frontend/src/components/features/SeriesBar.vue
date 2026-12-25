<script setup lang="ts">
/**
 * 系列筛选视图顶栏：处于 `series_id` 筛选且非批量模式时展示，
 * 提供一键合并下载整系列的入口（遵循系统默认导出格式）。
 */
import { BookOpen, Download } from '@lucide/vue'
import { novelApi } from '../../api'
import { BAR_SHELL_CLASS, barBtnClass, barContainerClass } from '../../lib/ui'
import { downloadUrl } from '../../lib/utils'
import type { FormatMode } from '../../types'

const props = defineProps<{
  seriesId: number
  seriesLabel?: string | null
  defaultExportFormat: FormatMode
}>()

function handleDownloadSeries() {
  downloadUrl(novelApi.seriesDownloadUrl(props.seriesId, props.defaultExportFormat))
}
</script>

<template>
  <div :class="BAR_SHELL_CLASS" data-testid="series-bar">
    <div :class="barContainerClass()">
      <div class="flex items-center gap-2 sm:gap-3">
        <span class="inline-flex items-center gap-1.5 text-sm font-semibold text-gray-800 min-w-0 truncate">
          <BookOpen class="h-4 w-4 text-blue-600 shrink-0" />
          <span class="truncate">{{ seriesLabel || `系列 #${seriesId}` }}</span>
        </span>

        <div class="ml-auto flex items-center shrink-0">
          <button
            type="button"
            :class="[barBtnClass('primary'), 'shrink-0 whitespace-nowrap']"
            data-testid="series-bar-download"
            @click="handleDownloadSeries"
          >
            <Download class="h-4 w-4" />
            下载整系列
          </button>
        </div>
      </div>
    </div>
  </div>
</template>
