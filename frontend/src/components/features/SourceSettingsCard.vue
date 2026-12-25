<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { Plus, RotateCcw, Save, SlidersHorizontal, Trash2 } from '@lucide/vue'
import { getApiErrorMessage } from '../../api'
import { useToast } from '../../composables'
import { INPUT_CLS } from '../../lib/ui'
import type { EsjConfig, LocalConfig, PixivConfig, SourceItem } from '../../types'
import AppSwitch from '../ui/AppSwitch.vue'
import SettingCard from '../ui/SettingCard.vue'
import SettingRow from '../ui/SettingRow.vue'

interface KeyValueRow {
  rowId: number
  key: string
  value: string
}

const props = defineProps<{
  source: SourceItem
  globalProxySummary: string
  saveConfig: (source: string, configPatch: Record<string, unknown>) => Promise<SourceItem>
}>()

const toast = useToast()

const inputCls = INPUT_CLS

let nextRowId = 1
const saving = ref(false)
const formError = ref('')

// Typed drafts per known source
const pixivDraft = ref<PixivConfig>({
  fold_series: false,
  max_concurrency: 5,
  min_interval: 2,
  cooling_duration: 120,
  task_timeout_sec: 1800,
  proxy_mode: 'inherit',
  proxy_url: '',
})

const esjDraft = ref<Omit<EsjConfig, 'chapter_passwords'>>({
  base_url: 'https://www.esjzone.cc',
  fold_series: true,
  download_images: true,
  request_interval_sec: 1,
  task_timeout_sec: 7200,
  proxy_mode: 'direct',
  proxy_url: '',
})
const esjPasswordRows = ref<KeyValueRow[]>([])

const localDraft = ref<LocalConfig>({
  fold_series: false,
  parse_filename_metadata: true,
  default_unknown_author: '未知作者',
})

const proxyDraft = ref<{ proxy_mode: 'inherit' | 'direct' | 'custom'; proxy_url: string }>({
  proxy_mode: 'inherit',
  proxy_url: '',
})

const allowProxyConfig = computed(() => Boolean(props.source.manifest.allow_proxy_config))

function buildRows(record: Record<string, string> | undefined): KeyValueRow[] {
  return Object.entries(record ?? {}).map(([key, value]) => ({
    rowId: nextRowId++,
    key,
    value: String(value ?? ''),
  }))
}

function syncFromSource(item: SourceItem): void {
  formError.value = ''
  const raw = item.config as Record<string, unknown>
  if (item.source === 'pixiv') {
    const cfg = raw as Partial<PixivConfig>
    pixivDraft.value = {
      fold_series: Boolean(cfg.fold_series ?? false),
      max_concurrency: Number(cfg.max_concurrency ?? 5),
      min_interval: Number(cfg.min_interval ?? 2),
      cooling_duration: Number(cfg.cooling_duration ?? 120),
      task_timeout_sec: Number(cfg.task_timeout_sec ?? 1800),
      proxy_mode: cfg.proxy_mode ?? 'inherit',
      proxy_url: String(cfg.proxy_url ?? ''),
    }
  } else if (item.source === 'esj') {
    const cfg = raw as Partial<EsjConfig>
    esjDraft.value = {
      base_url: String(cfg.base_url ?? 'https://www.esjzone.cc'),
      fold_series: Boolean(cfg.fold_series ?? true),
      download_images: Boolean(cfg.download_images ?? true),
      request_interval_sec: Number(cfg.request_interval_sec ?? 1),
      task_timeout_sec: Number(cfg.task_timeout_sec ?? 7200),
      proxy_mode: cfg.proxy_mode ?? 'direct',
      proxy_url: String(cfg.proxy_url ?? ''),
    }
    esjPasswordRows.value = buildRows(cfg.chapter_passwords)
  } else if (item.source === 'local') {
    const cfg = raw as Partial<LocalConfig>
    localDraft.value = {
      fold_series: Boolean(cfg.fold_series ?? false),
      parse_filename_metadata: Boolean(cfg.parse_filename_metadata ?? true),
      default_unknown_author: String(cfg.default_unknown_author ?? '未知作者'),
    }
  } else if (item.manifest.allow_proxy_config) {
    const mode = raw.proxy_mode
    proxyDraft.value = {
      proxy_mode: mode === 'direct' || mode === 'custom' || mode === 'inherit' ? mode : 'inherit',
      proxy_url: String(raw.proxy_url ?? ''),
    }
  }
}

// Compare serialized config values via an array of getters so unrelated object-identity
// refreshes (e.g. toggling `enabled` on Sources.vue) do not wipe unsaved draft edits.
watch(
  [() => props.source.source, () => JSON.stringify(props.source.config)],
  () => syncFromSource(props.source),
  { immediate: true },
)

const currentProxyMode = computed(() => {
  if (!allowProxyConfig.value) return null
  if (props.source.source === 'pixiv') return pixivDraft.value.proxy_mode
  if (props.source.source === 'esj') return esjDraft.value.proxy_mode
  return proxyDraft.value.proxy_mode
})

function buildPayload(): Record<string, unknown> | null {
  formError.value = ''
  if (props.source.source === 'pixiv') {
    const d = pixivDraft.value
    if (allowProxyConfig.value && d.proxy_mode === 'custom' && !d.proxy_url.trim()) {
      formError.value = '自定义代理模式下必须填写代理地址'
      return null
    }
    return {
      fold_series: d.fold_series,
      max_concurrency: Number(d.max_concurrency),
      min_interval: Number(d.min_interval),
      cooling_duration: Number(d.cooling_duration),
      task_timeout_sec: Number(d.task_timeout_sec),
      ...(allowProxyConfig.value
        ? { proxy_mode: d.proxy_mode, proxy_url: d.proxy_url.trim() }
        : {}),
    }
  }
  if (props.source.source === 'esj') {
    const d = esjDraft.value
    if (!d.base_url.trim()) {
      formError.value = '站点域名不能为空'
      return null
    }
    if (allowProxyConfig.value && d.proxy_mode === 'custom' && !d.proxy_url.trim()) {
      formError.value = '自定义代理模式下必须填写代理地址'
      return null
    }
    const chapter_passwords: Record<string, string> = {}
    for (const row of esjPasswordRows.value) {
      const k = row.key.trim()
      if (!k && !row.value) continue
      if (!k) {
        formError.value = '章节密码表中存在空键名'
        return null
      }
      if (Object.hasOwn(chapter_passwords, k)) {
        formError.value = `章节密码表中存在重复键名：${k}`
        return null
      }
      chapter_passwords[k] = row.value
    }
    return {
      base_url: d.base_url.trim(),
      fold_series: d.fold_series,
      download_images: d.download_images,
      request_interval_sec: Number(d.request_interval_sec),
      task_timeout_sec: Number(d.task_timeout_sec),
      ...(allowProxyConfig.value
        ? { proxy_mode: d.proxy_mode, proxy_url: d.proxy_url.trim() }
        : {}),
      chapter_passwords,
    }
  }
  if (props.source.source === 'local') {
    const d = localDraft.value
    return {
      fold_series: d.fold_series,
      parse_filename_metadata: d.parse_filename_metadata,
      default_unknown_author: d.default_unknown_author.trim() || '未知作者',
    }
  }
  if (allowProxyConfig.value) {
    const d = proxyDraft.value
    if (d.proxy_mode === 'custom' && !d.proxy_url.trim()) {
      formError.value = '自定义代理模式下必须填写代理地址'
      return null
    }
    return {
      proxy_mode: d.proxy_mode,
      proxy_url: d.proxy_url.trim(),
    }
  }
  return null
}

async function handleSave(): Promise<void> {
  if (saving.value) return
  const payload = buildPayload()
  if (!payload) return
  saving.value = true
  try {
    const updated = await props.saveConfig(props.source.source, payload)
    syncFromSource(updated)
    toast.success('书源配置已保存')
  } catch (err: unknown) {
    formError.value = getApiErrorMessage(err, '保存书源配置失败')
  } finally {
    saving.value = false
  }
}

function addPasswordRow(): void {
  esjPasswordRows.value = [...esjPasswordRows.value, { rowId: nextRowId++, key: '', value: '' }]
}

function removePasswordRow(rowId: number): void {
  esjPasswordRows.value = esjPasswordRows.value.filter((row) => row.rowId !== rowId)
}
</script>

<template>
  <SettingCard title="参数配置" data-testid="source-settings-section">
    <template #icon>
      <SlidersHorizontal class="w-4 h-4 text-blue-600" />
    </template>
    <template #actions>
      <div class="flex flex-wrap items-center gap-2">
        <div
          v-if="currentProxyMode === 'inherit'"
          data-testid="inherit-global-proxy-hint"
          class="flex flex-wrap items-center gap-1.5 text-xs text-gray-500 mr-2"
        >
          <span>
            全局代理：<code class="bg-gray-100 px-1 rounded font-mono">{{ globalProxySummary }}</code>
          </span>
          <router-link to="/settings" class="text-blue-600 hover:underline font-medium">
            修改 →
          </router-link>
        </div>
        <button
          type="button"
          class="inline-flex items-center gap-1 px-2.5 py-1 rounded-md border border-gray-300 bg-white text-xs font-medium text-gray-600 hover:bg-gray-50 cursor-pointer"
          :disabled="saving"
          @click="syncFromSource(source)"
        >
          <RotateCcw class="w-3.5 h-3.5" /> 重置
        </button>
        <button
          type="button"
          data-testid="save-source-config-btn"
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

    <!-- Pixiv -->
    <div v-if="source.source === 'pixiv'" class="divide-y divide-gray-100">
      <SettingRow label="折叠系列作品" layout="switch" help="在列表中将同一系列的多章折叠为单张系列卡片">
        <AppSwitch v-model="pixivDraft.fold_series" aria-label="折叠系列作品" data-testid="source-switch-fold_series" />
      </SettingRow>
      <SettingRow label="最大并发数" for-id="pixiv-max-concurrency" help="取值范围 1 ~ 20">
        <input id="pixiv-max-concurrency" v-model.number="pixivDraft.max_concurrency" type="number" min="1" max="20" :class="`${inputCls} sm:max-w-xs sm:ml-auto`" data-testid="source-input-max_concurrency" />
      </SettingRow>
      <SettingRow label="最小请求间隔 (秒)" for-id="pixiv-min-interval" help="取值范围 0 ~ 60">
        <input id="pixiv-min-interval" v-model.number="pixivDraft.min_interval" type="number" step="any" min="0" max="60" :class="`${inputCls} sm:max-w-xs sm:ml-auto`" data-testid="source-input-min_interval" />
      </SettingRow>
      <SettingRow label="限流冷却时间 (秒)" for-id="pixiv-cooling" help="取值范围 0 ~ 3600">
        <input id="pixiv-cooling" v-model.number="pixivDraft.cooling_duration" type="number" min="0" max="3600" :class="`${inputCls} sm:max-w-xs sm:ml-auto`" data-testid="source-input-cooling_duration" />
      </SettingRow>
      <SettingRow label="任务超时 (秒)" for-id="pixiv-timeout" help="取值范围 0 ~ 86400（0 表示不限时）">
        <input id="pixiv-timeout" v-model.number="pixivDraft.task_timeout_sec" type="number" step="any" min="0" max="86400" :class="`${inputCls} sm:max-w-xs sm:ml-auto`" data-testid="source-input-task_timeout_sec" />
      </SettingRow>
      <template v-if="allowProxyConfig">
        <SettingRow label="代理模式" for-id="pixiv-proxy-mode">
          <select id="pixiv-proxy-mode" v-model="pixivDraft.proxy_mode" :class="`${inputCls} bg-white sm:max-w-xs sm:ml-auto`" data-testid="source-select-proxy_mode">
            <option value="inherit">继承全局代理</option>
            <option value="direct">直连（不使用代理）</option>
            <option value="custom">自定义代理</option>
          </select>
        </SettingRow>
        <SettingRow v-if="pixivDraft.proxy_mode === 'custom'" label="自定义代理地址" for-id="pixiv-proxy-url">
          <input id="pixiv-proxy-url" v-model="pixivDraft.proxy_url" type="text" placeholder="例如 http://127.0.0.1:7890" :class="`${inputCls} font-mono sm:max-w-lg sm:ml-auto`" data-testid="source-input-proxy_url" />
        </SettingRow>
      </template>
    </div>

    <!-- ESJZone -->
    <div v-else-if="source.source === 'esj'" class="divide-y divide-gray-100">
      <SettingRow label="站点域名" for-id="esj-base-url" help="支持自定义镜像域名（禁止回环与内网 IP）">
        <input id="esj-base-url" v-model="esjDraft.base_url" type="text" placeholder="https://www.esjzone.cc" :class="`${inputCls} font-mono sm:max-w-lg sm:ml-auto`" data-testid="source-input-base_url" />
      </SettingRow>
      <SettingRow label="折叠系列作品" layout="switch" help="将整本书的多章节折叠为单张系列卡片">
        <AppSwitch v-model="esjDraft.fold_series" aria-label="折叠系列作品" data-testid="source-switch-fold_series" />
      </SettingRow>
      <SettingRow label="下载插图" layout="switch" help="下载正文插图并打包进 EPUB3">
        <AppSwitch v-model="esjDraft.download_images" aria-label="下载插图" data-testid="source-switch-download_images" />
      </SettingRow>
      <SettingRow label="请求间隔 (秒)" for-id="esj-interval" help="取值范围 0 ~ 60">
        <input id="esj-interval" v-model.number="esjDraft.request_interval_sec" type="number" step="any" min="0" max="60" :class="`${inputCls} sm:max-w-xs sm:ml-auto`" data-testid="source-input-request_interval_sec" />
      </SettingRow>
      <SettingRow label="任务超时 (秒)" for-id="esj-timeout" help="取值范围 0 ~ 86400（0 表示不限时）">
        <input id="esj-timeout" v-model.number="esjDraft.task_timeout_sec" type="number" step="any" min="0" max="86400" :class="`${inputCls} sm:max-w-xs sm:ml-auto`" data-testid="source-input-task_timeout_sec" />
      </SettingRow>
      <template v-if="allowProxyConfig">
        <SettingRow label="代理模式" for-id="esj-proxy-mode">
          <select id="esj-proxy-mode" v-model="esjDraft.proxy_mode" :class="`${inputCls} bg-white sm:max-w-xs sm:ml-auto`" data-testid="source-select-proxy_mode">
            <option value="inherit">继承全局代理</option>
            <option value="direct">直连（不使用代理）</option>
            <option value="custom">自定义代理</option>
          </select>
        </SettingRow>
        <SettingRow v-if="esjDraft.proxy_mode === 'custom'" label="自定义代理地址" for-id="esj-proxy-url">
          <input id="esj-proxy-url" v-model="esjDraft.proxy_url" type="text" placeholder="例如 http://127.0.0.1:7890" :class="`${inputCls} font-mono sm:max-w-lg sm:ml-auto`" data-testid="source-input-proxy_url" />
        </SettingRow>
      </template>
      <SettingRow label="章节密码表" layout="top" help="键格式为 book_id/chapter_id、book_id/* 或 *">
        <div class="w-full sm:max-w-xl sm:ml-auto space-y-1.5" data-testid="source-kv-chapter_passwords">
          <div v-for="(row, idx) in esjPasswordRows" :key="row.rowId" class="flex items-center gap-2">
            <input v-model="row.key" type="text" placeholder="键（如 1660702902/*）" aria-label="键" :data-testid="`source-kv-key-chapter_passwords-${idx}`" :class="`${inputCls} font-mono flex-1 min-w-0`" />
            <input v-model="row.value" type="text" placeholder="密码" aria-label="值" :data-testid="`source-kv-val-chapter_passwords-${idx}`" :class="`${inputCls} flex-1 min-w-0`" />
            <button type="button" class="p-1.5 text-gray-400 hover:text-red-600 rounded hover:bg-red-50 cursor-pointer shrink-0" aria-label="删除条目" @click="removePasswordRow(row.rowId)">
              <Trash2 class="w-4 h-4" />
            </button>
          </div>
          <button type="button" data-testid="source-kv-add-chapter_passwords" class="inline-flex items-center gap-1 px-2.5 py-1 rounded-md border border-dashed border-gray-300 text-xs font-medium text-gray-600 hover:border-blue-400 hover:text-blue-600 cursor-pointer" @click="addPasswordRow">
            <Plus class="w-3.5 h-3.5" /> 添加条目
          </button>
        </div>
      </SettingRow>
    </div>

    <!-- Local -->
    <div v-else-if="source.source === 'local'" class="divide-y divide-gray-100">
      <SettingRow label="折叠系列作品" layout="switch" help="在列表中将同一本地系列折叠为单张系列卡片">
        <AppSwitch v-model="localDraft.fold_series" aria-label="折叠系列作品" data-testid="source-switch-fold_series" />
      </SettingRow>
      <SettingRow label="解析文件名元数据" layout="switch" help="上传时自动从文件名提取标题与作者">
        <AppSwitch v-model="localDraft.parse_filename_metadata" aria-label="解析文件名元数据" data-testid="source-switch-parse_filename_metadata" />
      </SettingRow>
      <SettingRow label="未知作者默认名" for-id="local-default-author">
        <input id="local-default-author" v-model="localDraft.default_unknown_author" type="text" placeholder="未知作者" :class="`${inputCls} sm:max-w-xs sm:ml-auto`" data-testid="source-input-default_unknown_author" />
      </SettingRow>
    </div>

    <!-- Future / generic source with proxy config -->
    <div v-else-if="allowProxyConfig" class="divide-y divide-gray-100">
      <SettingRow label="代理模式" :for-id="`${source.source}-proxy-mode`">
        <select :id="`${source.source}-proxy-mode`" v-model="proxyDraft.proxy_mode" :class="`${inputCls} bg-white sm:max-w-xs sm:ml-auto`" data-testid="source-select-proxy_mode">
          <option value="inherit">继承全局代理</option>
          <option value="direct">直连（不使用代理）</option>
          <option value="custom">自定义代理</option>
        </select>
      </SettingRow>
      <SettingRow v-if="proxyDraft.proxy_mode === 'custom'" label="自定义代理地址" :for-id="`${source.source}-proxy-url`">
        <input :id="`${source.source}-proxy-url`" v-model="proxyDraft.proxy_url" type="text" placeholder="例如 http://127.0.0.1:7890" :class="`${inputCls} font-mono sm:max-w-lg sm:ml-auto`" data-testid="source-input-proxy_url" />
      </SettingRow>
    </div>
  </SettingCard>
</template>
