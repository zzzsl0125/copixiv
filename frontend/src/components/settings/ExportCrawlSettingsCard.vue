<script setup lang="ts">
import { ref, watch } from 'vue'
import { Download, RotateCcw, Save } from '@lucide/vue'
import { getApiErrorMessage } from '../../api'
import { useToast } from '../../composables'
import { INPUT_CLS } from '../../lib/ui'
import type { FormatMode, SystemConfig, SystemConfigUpdate } from '../../types'
import SettingCard from '../ui/SettingCard.vue'
import SettingRow from '../ui/SettingRow.vue'

const DEFAULT_BATCH_NAMING = '{author_name}/{series_name}/#{series_index}_{title}_{id}'

const props = defineProps<{
  config: SystemConfig
  save: (patch: SystemConfigUpdate) => Promise<SystemConfig>
}>()

const toast = useToast()
const inputCls = INPUT_CLS

const batchNaming = ref(DEFAULT_BATCH_NAMING)
const defaultExportFormat = ref<FormatMode>('txt')
const exportRetentionHours = ref(24)
const failedMaxRetries = ref(3)
const authorCooldownHours = ref(23)
const defaultTaskTimeoutSec = ref(1800)

const saving = ref(false)
const formError = ref('')

function syncFromProps() {
  batchNaming.value = props.config.batch_download_naming
  defaultExportFormat.value = props.config.default_export_format ?? 'txt'
  exportRetentionHours.value = props.config.export_retention_hours
  failedMaxRetries.value = props.config.failed_max_retries
  authorCooldownHours.value = props.config.author_update_cooldown_hours
  defaultTaskTimeoutSec.value = props.config.default_task_timeout_sec
  formError.value = ''
}

watch(
  [
    () => props.config.batch_download_naming,
    () => props.config.default_export_format ?? 'txt',
    () => props.config.export_retention_hours,
    () => props.config.failed_max_retries,
    () => props.config.author_update_cooldown_hours,
    () => props.config.default_task_timeout_sec,
  ],
  syncFromProps,
  { immediate: true },
)

async function handleSave() {
  if (saving.value) return
  formError.value = ''
  const naming = batchNaming.value.trim()
  if (!naming || !naming.includes('{id}')) {
    formError.value = '命名规则不能为空且必须包含 {id}'
    return
  }
  const retention = Number(exportRetentionHours.value)
  if (!Number.isInteger(retention) || retention < 1 || retention > 168) {
    formError.value = '导出包保留时长必须在 1 ~ 168 小时之间'
    return
  }
  const retries = Number(failedMaxRetries.value)
  if (!Number.isInteger(retries) || retries < 1 || retries > 20) {
    formError.value = '失败自动重试上限必须在 1 ~ 20 之间'
    return
  }
  const cooldown = Number(authorCooldownHours.value)
  if (!Number.isInteger(cooldown) || cooldown < 0 || cooldown > 168) {
    formError.value = '作者抓取冷却时间必须在 0 ~ 168 小时之间'
    return
  }
  const timeout = Number(defaultTaskTimeoutSec.value)
  if (!Number.isInteger(timeout) || timeout < 0 || timeout > 86_400) {
    formError.value = '通用任务默认超时必须在 0 ~ 86400 秒之间'
    return
  }

  saving.value = true
  try {
    await props.save({
      batch_download_naming: naming,
      default_export_format: defaultExportFormat.value,
      export_retention_hours: retention,
      failed_max_retries: retries,
      author_update_cooldown_hours: cooldown,
      default_task_timeout_sec: timeout,
    })
    toast.success('导出与抓取维护配置已保存')
  } catch (err: unknown) {
    formError.value = getApiErrorMessage(err, '保存配置失败')
  } finally {
    saving.value = false
  }
}
</script>

<template>
  <SettingCard title="下载导出与抓取维护" data-testid="settings-export-card">
    <template #icon>
      <Download class="w-4 h-4 text-indigo-600" />
    </template>
    <template #actions>
      <div class="flex items-center gap-2">
        <button
          type="button"
          class="inline-flex items-center gap-1 px-2.5 py-1 rounded-md border border-gray-300 bg-white text-xs font-medium text-gray-600 hover:bg-gray-50 cursor-pointer"
          :disabled="saving"
          @click="syncFromProps"
        >
          <RotateCcw class="w-3.5 h-3.5" /> 重置
        </button>
        <button
          type="button"
          data-testid="save-export-crawl-btn"
          class="inline-flex items-center gap-1 px-3 py-1 rounded-md bg-blue-600 text-xs font-medium text-white hover:bg-blue-700 disabled:opacity-50 cursor-pointer"
          :disabled="saving"
          @click="void handleSave()"
        >
          <Save class="w-3.5 h-3.5" /> {{ saving ? '保存中…' : '保存' }}
        </button>
      </div>
    </template>

    <p v-if="formError" class="mb-3 text-xs text-red-600 bg-red-50 border border-red-200 rounded px-3 py-2">
      {{ formError }}
    </p>

    <div class="divide-y divide-gray-100">
      <SettingRow label="批量导出默认命名" for-id="setting-batch-naming" help="必须包含 {id}；支持 {title}、{author_name}、{series_name}、{source} 等变量">
        <div class="flex items-center gap-2 w-full">
          <input
            id="setting-batch-naming"
            v-model="batchNaming"
            type="text"
            data-testid="input-batch-naming"
            :class="`${inputCls} font-mono text-xs`"
          />
          <button
            v-if="batchNaming.trim() !== DEFAULT_BATCH_NAMING"
            type="button"
            class="px-2 py-1 rounded text-xs font-medium text-gray-600 hover:bg-gray-100 border border-gray-300 shrink-0 cursor-pointer"
            @click="batchNaming = DEFAULT_BATCH_NAMING"
          >
            默认
          </button>
        </div>
      </SettingRow>

      <SettingRow label="默认导出格式" for-id="setting-default-export-format" help="单篇下载及批量导出未指定格式时默认使用">
        <select
          id="setting-default-export-format"
          v-model="defaultExportFormat"
          data-testid="select-default-export-format"
          :class="`${inputCls} bg-white sm:max-w-xs sm:ml-auto`"
        >
          <option value="txt">纯文本 (TXT)</option>
          <option value="prefer_epub">优先 EPUB（插图卷）</option>
        </select>
      </SettingRow>

      <SettingRow label="导出包保留时长 (小时)" for-id="setting-export-retention-hours" help="取值范围 1 ~ 168 小时">
        <input id="setting-export-retention-hours" v-model.number="exportRetentionHours" type="number" min="1" max="168" :class="`${inputCls} sm:max-w-xs sm:ml-auto`" />
      </SettingRow>

      <SettingRow label="失败自动重试上限" for-id="setting-failed-max-retries" help="取值范围 1 ~ 20">
        <input id="setting-failed-max-retries" v-model.number="failedMaxRetries" type="number" min="1" max="20" :class="`${inputCls} sm:max-w-xs sm:ml-auto`" />
      </SettingRow>

      <SettingRow label="作者抓取冷却 (小时)" for-id="setting-author-cooldown-hours" help="取值范围 0 ~ 168（0 表示不启用）">
        <input id="setting-author-cooldown-hours" v-model.number="authorCooldownHours" type="number" min="0" max="168" :class="`${inputCls} sm:max-w-xs sm:ml-auto`" />
      </SettingRow>

      <SettingRow label="通用任务默认超时 (秒)" for-id="setting-default-task-timeout" help="取值范围 0 ~ 86400（0 表示不限时）">
        <input id="setting-default-task-timeout" v-model.number="defaultTaskTimeoutSec" type="number" min="0" max="86400" :class="`${inputCls} sm:max-w-xs sm:ml-auto`" />
      </SettingRow>
    </div>
  </SettingCard>
</template>
