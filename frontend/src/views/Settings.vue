<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import {
  Bell,
  CheckCircle2,
  Download,
  Globe,
  RefreshCw,
  Send,
  Server,
  SlidersHorizontal,
  Wrench,
  XCircle,
} from '@lucide/vue'
import { getApiErrorMessage } from '../api'
import type { BrowseOrderBy } from '../config'
import { DEFAULT_BROWSE_DEFAULTS } from '../config'
import {
  blurOnEnter,
  settingInputClass,
  useAutoSaveFields,
  useSystem,
  useToast,
} from '../composables'
import {
  DEFAULT_LIKE_TIERS,
  DEFAULT_TEXT_TIERS,
  formatLikeTiersInput,
  formatTextTiersInput,
  formatTierLabel,
  parseLikeTiersInput,
  parseTextTiersInput,
  resolveLikeTiers,
  resolveTextTiers,
} from '../lib/filterTiers'
import type { SystemConfig, SystemConfigUpdate, TelegramTestResponse } from '../types'
import PageHeader from '../components/features/PageHeader.vue'
import AppSwitch from '../components/ui/AppSwitch.vue'
import ErrorAlert from '../components/ui/ErrorAlert.vue'
import HelpTooltip from '../components/ui/HelpTooltip.vue'
import NumericSettingRow from '../components/ui/NumericSettingRow.vue'
import SettingCard from '../components/ui/SettingCard.vue'
import SettingRow from '../components/ui/SettingRow.vue'

defineOptions({ inheritAttrs: false })
defineEmits<{ (e: 'toggle-sidebar'): void }>()

const DEFAULT_BATCH_NAMING = '{author_name}/{series_name}/#{series_index}_{title}_{id}'

type ExportFormat = 'txt' | 'prefer_epub'

type IntSettingFieldKey =
  | 'default_page_size'
  | 'search_history_limit'
  | 'export_retention_hours'
  | 'failed_max_retries'
  | 'author_update_cooldown_hours'
  | 'default_task_timeout_sec'
  | 'epub_stale_days'

type SettingFieldKey =
  | 'global_proxy_url'
  | 'telegram_enabled'
  | 'telegram_bot_token'
  | 'telegram_chat_id'
  | 'exclude_blocked_tag_novels'
  | 'batch_download_naming'
  | 'default_export_format'
  | 'default_order_by'
  | 'like_filter_tiers'
  | 'text_filter_tiers'
  | IntSettingFieldKey

const toast = useToast()
const {
  systemConfig,
  loading,
  error,
  reload,
  updateConfig,
  testTelegram,
  isTestingTelegram,
} = useSystem()

const {
  savingFields,
  savedFields,
  fieldErrors,
  setError,
  clearError,
  clearAllErrors,
  onFocus,
  onBlurFocus,
  isFieldLocked,
  runSave,
} = useAutoSaveFields<SettingFieldKey>({ toast })

const NUMERIC_FIELD_SPECS: Record<
  IntSettingFieldKey,
  { min: number; max: number; label: string }
> = {
  default_page_size: { min: 10, max: 100, label: '每页加载数量' },
  search_history_limit: { min: 10, max: 200, label: '搜索历史保留条数' },
  export_retention_hours: { min: 1, max: 168, label: '导出包保留时长' },
  failed_max_retries: { min: 1, max: 20, label: '失败自动重试上限' },
  author_update_cooldown_hours: { min: 0, max: 168, label: '作者抓取冷却时间' },
  default_task_timeout_sec: { min: 0, max: 86_400, label: '通用任务默认超时' },
  epub_stale_days: { min: 1, max: 90, label: 'EPUB 过期核验天数' },
}

// Per-field draft values
const globalProxyDraft = ref('')
const telegramEnabledDraft = ref(false)
const telegramTokenDraft = ref('')
const telegramChatIdDraft = ref('')
const excludeBlockedDraft = ref(true)
const batchNamingDraft = ref(DEFAULT_BATCH_NAMING)
const defaultExportFormatDraft = ref<ExportFormat>('txt')
const defaultOrderByDraft = ref<BrowseOrderBy>(DEFAULT_BROWSE_DEFAULTS.order_by)
const likeTiersDraft = ref(
  formatLikeTiersInput(DEFAULT_LIKE_TIERS, DEFAULT_BROWSE_DEFAULTS.min_like),
)
const textTiersDraft = ref(
  formatTextTiersInput(DEFAULT_TEXT_TIERS, DEFAULT_BROWSE_DEFAULTS.min_text),
)
const numericDrafts = reactive<Record<IntSettingFieldKey, number | string>>({
  default_page_size: DEFAULT_BROWSE_DEFAULTS.page_size,
  search_history_limit: 50,
  export_retention_hours: 24,
  failed_max_retries: 3,
  author_update_cooldown_hours: 23,
  default_task_timeout_sec: 1800,
  epub_stale_days: 7,
})

const currentLikeTiers = computed(() => resolveLikeTiers(systemConfig.value))
const likeTiersPreview = computed(() => {
  const parsed = parseLikeTiersInput(likeTiersDraft.value)
  if (typeof parsed !== 'string') return parsed
  return {
    tiers: [...currentLikeTiers.value],
    defaultValue: systemConfig.value?.default_min_like ?? DEFAULT_BROWSE_DEFAULTS.min_like,
  }
})

const telegramTestResult = ref<TelegramTestResponse | null>(null)

function syncFieldDraft(field: SettingFieldKey, cfg: SystemConfig) {
  if (field in NUMERIC_FIELD_SPECS) {
    const intKey = field as IntSettingFieldKey
    numericDrafts[intKey] = cfg[intKey]
    return
  }
  switch (field) {
    case 'global_proxy_url':
      globalProxyDraft.value = cfg.global_proxy_url
      break
    case 'telegram_enabled':
      telegramEnabledDraft.value = cfg.telegram_enabled
      break
    case 'telegram_bot_token':
      telegramTokenDraft.value = ''
      break
    case 'telegram_chat_id':
      telegramChatIdDraft.value = cfg.telegram_chat_id
      break
    case 'exclude_blocked_tag_novels':
      excludeBlockedDraft.value = cfg.exclude_blocked_tag_novels
      break
    case 'batch_download_naming':
      batchNamingDraft.value = cfg.batch_download_naming
      break
    case 'default_export_format':
      defaultExportFormatDraft.value = cfg.default_export_format ?? 'txt'
      break
    case 'default_order_by':
      defaultOrderByDraft.value = cfg.default_order_by
      break
    case 'like_filter_tiers':
      likeTiersDraft.value = formatLikeTiersInput(resolveLikeTiers(cfg), cfg.default_min_like)
      break
    case 'text_filter_tiers':
      textTiersDraft.value = formatTextTiersInput(resolveTextTiers(cfg), cfg.default_min_text)
      break
  }
}

const ALL_SYNCABLE_FIELDS: SettingFieldKey[] = [
  'global_proxy_url',
  'telegram_enabled',
  'telegram_bot_token',
  'telegram_chat_id',
  'exclude_blocked_tag_novels',
  'batch_download_naming',
  'default_export_format',
  'default_order_by',
  'like_filter_tiers',
  'text_filter_tiers',
  ...(Object.keys(NUMERIC_FIELD_SPECS) as IntSettingFieldKey[]),
]

watch(
  systemConfig,
  (nextCfg) => {
    if (!nextCfg) return
    for (const field of ALL_SYNCABLE_FIELDS) {
      if (isFieldLocked(field)) continue
      syncFieldDraft(field, nextCfg)
    }
  },
  { immediate: true },
)

async function commitFieldPatch(
  field: SettingFieldKey,
  patch: SystemConfigUpdate,
  errorFallback: string,
): Promise<SystemConfig | null> {
  const res = await runSave(field, () => updateConfig(patch), errorFallback)
  if (!res.ok) return null
  syncFieldDraft(field, res.data)
  return res.data
}

function revertAndBlur(field: SettingFieldKey, event: KeyboardEvent) {
  clearError(field)
  if (systemConfig.value) {
    syncFieldDraft(field, systemConfig.value)
  }
  onBlurFocus(field)
  blurOnEnter(event)
}

async function saveProxyOnBlur() {
  onBlurFocus('global_proxy_url')
  const cfg = systemConfig.value
  if (!cfg || savingFields.global_proxy_url) return
  const raw = globalProxyDraft.value.trim()
  if (raw === cfg.global_proxy_url.trim()) {
    clearError('global_proxy_url')
    globalProxyDraft.value = cfg.global_proxy_url
    return
  }
  if (raw && /\s/.test(raw)) {
    setError('global_proxy_url', '全局代理地址不能包含空白字符')
    return
  }
  await commitFieldPatch('global_proxy_url', { global_proxy_url: raw }, '保存全局代理失败')
}

async function saveTelegramTokenOnBlur() {
  onBlurFocus('telegram_bot_token')
  if (savingFields.telegram_bot_token) return
  const raw = telegramTokenDraft.value
  if (raw === '') {
    clearError('telegram_bot_token')
    return
  }
  const trimmed = raw.trim()
  if (!trimmed) {
    setError('telegram_bot_token', 'Telegram Bot Token 不能为空白')
    return
  }
  await commitFieldPatch(
    'telegram_bot_token',
    { telegram_bot_token: trimmed },
    '保存 Bot Token 失败',
  )
}

async function handleClearTelegramToken() {
  if (savingFields.telegram_bot_token) return
  await commitFieldPatch(
    'telegram_bot_token',
    { clear_telegram_bot_token: true },
    '清除 Bot Token 失败',
  )
}

async function saveChatIdOnBlur() {
  onBlurFocus('telegram_chat_id')
  const cfg = systemConfig.value
  if (!cfg || savingFields.telegram_chat_id) return
  const raw = telegramChatIdDraft.value.trim()
  if (raw === cfg.telegram_chat_id.trim()) {
    clearError('telegram_chat_id')
    telegramChatIdDraft.value = cfg.telegram_chat_id
    return
  }
  await commitFieldPatch('telegram_chat_id', { telegram_chat_id: raw }, '保存 Chat ID 失败')
}

async function saveBatchNamingOnBlur() {
  onBlurFocus('batch_download_naming')
  const cfg = systemConfig.value
  if (!cfg || savingFields.batch_download_naming) return
  const raw = batchNamingDraft.value.trim()
  if (raw === cfg.batch_download_naming.trim()) {
    clearError('batch_download_naming')
    batchNamingDraft.value = cfg.batch_download_naming
    return
  }
  if (!raw) {
    setError('batch_download_naming', '批量导出默认命名规则不能为空')
    return
  }
  if (!raw.includes('{id}')) {
    setError('batch_download_naming', '命名规则必须包含 {id} 以确保文件名唯一')
    return
  }
  await commitFieldPatch(
    'batch_download_naming',
    { batch_download_naming: raw },
    '保存默认命名规则失败',
  )
}

async function handleResetBatchNaming() {
  if (savingFields.batch_download_naming) return
  batchNamingDraft.value = DEFAULT_BATCH_NAMING
  await commitFieldPatch(
    'batch_download_naming',
    { batch_download_naming: DEFAULT_BATCH_NAMING },
    '重置默认命名规则失败',
  )
}

function parseBoundedInt(
  raw: number | string,
  label: string,
  min: number,
  max: number,
): number | string {
  if (raw === '' || raw === null || raw === undefined) {
    return `${label}不能为空`
  }
  const num = typeof raw === 'number' ? raw : Number(String(raw).trim())
  if (!Number.isInteger(num)) {
    return `${label}必须是整数`
  }
  if (num < min || num > max) {
    return `${label}必须在 ${min} ~ ${max} 之间`
  }
  return num
}

async function saveIntFieldOnBlur(field: IntSettingFieldKey) {
  onBlurFocus(field)
  const cfg = systemConfig.value
  if (!cfg || savingFields[field]) return
  const spec = NUMERIC_FIELD_SPECS[field]
  const parsed = parseBoundedInt(numericDrafts[field], spec.label, spec.min, spec.max)
  if (typeof parsed === 'string') {
    setError(field, parsed)
    return
  }
  if (parsed === cfg[field]) {
    clearError(field)
    return
  }
  await commitFieldPatch(field, { [field]: parsed } as SystemConfigUpdate, `保存${spec.label}失败`)
}

async function handleToggleTelegramEnabled(next: boolean) {
  if (savingFields.telegram_enabled) return
  const prev = telegramEnabledDraft.value
  telegramEnabledDraft.value = next
  const updated = await commitFieldPatch(
    'telegram_enabled',
    { telegram_enabled: next },
    '切换通知开关失败',
  )
  if (!updated) telegramEnabledDraft.value = prev
}

async function handleToggleExcludeBlocked(next: boolean) {
  if (savingFields.exclude_blocked_tag_novels) return
  const prev = excludeBlockedDraft.value
  excludeBlockedDraft.value = next
  const updated = await commitFieldPatch(
    'exclude_blocked_tag_novels',
    { exclude_blocked_tag_novels: next },
    '切换排除开关失败',
  )
  if (!updated) excludeBlockedDraft.value = prev
}

async function handleChangeOrderBy(next: string) {
  if (savingFields.default_order_by) return
  const cfg = systemConfig.value
  if (!cfg || next === cfg.default_order_by) return
  const prev = defaultOrderByDraft.value
  defaultOrderByDraft.value = next as BrowseOrderBy
  const updated = await commitFieldPatch(
    'default_order_by',
    { default_order_by: next as BrowseOrderBy },
    '保存默认排序失败',
  )
  if (!updated) defaultOrderByDraft.value = prev
}

async function saveLikeTiersOnBlur() {
  onBlurFocus('like_filter_tiers')
  const cfg = systemConfig.value
  if (!cfg || savingFields.like_filter_tiers) return
  const parsed = parseLikeTiersInput(likeTiersDraft.value)
  if (typeof parsed === 'string') {
    setError('like_filter_tiers', parsed)
    return
  }
  const nextStr = formatLikeTiersInput(parsed.tiers, parsed.defaultValue)
  const currentStr = formatLikeTiersInput(resolveLikeTiers(cfg), cfg.default_min_like)
  if (nextStr === currentStr) {
    clearError('like_filter_tiers')
    likeTiersDraft.value = currentStr
    return
  }
  await commitFieldPatch(
    'like_filter_tiers',
    {
      like_filter_tiers: parsed.tiers,
      default_min_like: parsed.defaultValue,
    },
    '保存点赞档位失败',
  )
}

async function saveTextTiersOnBlur() {
  onBlurFocus('text_filter_tiers')
  const cfg = systemConfig.value
  if (!cfg || savingFields.text_filter_tiers) return
  const parsed = parseTextTiersInput(textTiersDraft.value)
  if (typeof parsed === 'string') {
    setError('text_filter_tiers', parsed)
    return
  }
  const nextStr = formatTextTiersInput(parsed.tiers, parsed.defaultValue)
  const currentStr = formatTextTiersInput(resolveTextTiers(cfg), cfg.default_min_text)
  if (nextStr === currentStr) {
    clearError('text_filter_tiers')
    textTiersDraft.value = currentStr
    return
  }
  await commitFieldPatch(
    'text_filter_tiers',
    {
      text_filter_tiers: parsed.tiers,
      default_min_text: parsed.defaultValue,
    },
    '保存字数档位失败',
  )
}

async function handleChangeExportFormat(next: string) {
  if (savingFields.default_export_format) return
  const cfg = systemConfig.value
  if (!cfg || next === cfg.default_export_format) return
  const prev = defaultExportFormatDraft.value
  defaultExportFormatDraft.value = next as ExportFormat
  const updated = await commitFieldPatch(
    'default_export_format',
    { default_export_format: next as ExportFormat },
    '保存默认导出格式失败',
  )
  if (!updated) defaultExportFormatDraft.value = prev
}

async function handleTestTelegram() {
  if (isTestingTelegram.value) return
  try {
    const res = await testTelegram({
      bot_token: telegramTokenDraft.value.trim() || undefined,
      chat_id: telegramChatIdDraft.value.trim() || undefined,
    })
    telegramTestResult.value = res
    if (res.ok) {
      toast.success(res.message)
    } else {
      toast.error(res.message)
    }
  } catch (err: unknown) {
    const message = getApiErrorMessage(err, '测试通知发送失败')
    telegramTestResult.value = { ok: false, message, latency_ms: null }
    toast.error(message)
  }
}

async function handleReload() {
  clearAllErrors()
  const fresh = await reload()
  if (fresh) {
    for (const field of ALL_SYNCABLE_FIELDS) syncFieldDraft(field, fresh)
  }
}

const showResetBatchNaming = computed(
  () => batchNamingDraft.value.trim() !== DEFAULT_BATCH_NAMING,
)

const runtimeInfo = computed(() => systemConfig.value?.runtime_info ?? null)
</script>

<template>
  <div class="flex-1 flex flex-col min-w-0 bg-gray-50">
    <PageHeader title="其他设置" @toggle-sidebar="$emit('toggle-sidebar')" />

    <main class="w-full max-w-4xl mx-auto px-4 sm:px-6 py-5 flex-grow">
      <ErrorAlert :message="error" :retryable="true" @retry="void handleReload()" />

      <div
        v-if="loading && !systemConfig"
        class="bg-white rounded-lg shadow border border-gray-200 p-10 flex flex-col items-center justify-center text-gray-500"
      >
        <RefreshCw class="w-6 h-6 animate-spin text-blue-500 mb-2" />
        <span>正在加载设置...</span>
      </div>

      <div v-else-if="systemConfig" class="space-y-4">
        <!-- 1. 网络与代理 -->
        <SettingCard title="网络与代理" data-testid="settings-proxy-card">
          <template #icon>
            <Globe class="w-4 h-4 text-blue-600" />
          </template>
          <template #actions>
            <div class="flex items-center gap-3 text-xs text-gray-500">
              <span v-if="(systemConfig.runtime_info.inheriting_proxy_sources ?? []).length > 0">
                跟随全局：{{ (systemConfig.runtime_info.inheriting_proxy_sources ?? []).join('、') }}
              </span>
              <router-link
                to="/sources"
                class="text-blue-600 hover:text-blue-700 hover:underline font-medium"
              >
                书源管理 →
              </router-link>
            </div>
          </template>

          <div class="divide-y divide-gray-100">
            <SettingRow
              label="全局代理地址"
              for-id="setting-global-proxy"
              help="支持 HTTP / HTTPS 代理（如 http://127.0.0.1:7890），留空表示直连"
              help-label="全局代理地址说明"
              :saving="savingFields.global_proxy_url"
              :saved="savedFields.global_proxy_url"
              saved-test-id="saved-global_proxy_url"
            >
              <input
                id="setting-global-proxy"
                v-model="globalProxyDraft"
                type="text"
                data-testid="input-global-proxy"
                placeholder="例如 http://127.0.0.1:7890（留空则直连）"
                :class="settingInputClass(Boolean(fieldErrors.global_proxy_url), 'font-mono')"
                @focus="onFocus('global_proxy_url')"
                @blur="void saveProxyOnBlur()"
                @keydown.enter.prevent="blurOnEnter"
                @keydown.esc.prevent="revertAndBlur('global_proxy_url', $event)"
              />
            </SettingRow>
          </div>
        </SettingCard>

        <!-- 2. 消息通知（Telegram） -->
        <SettingCard title="消息通知（Telegram）" data-testid="settings-telegram-card">
          <template #icon>
            <Bell class="w-4 h-4 text-indigo-600" />
          </template>
          <template #title-extra>
            <span
              class="inline-flex items-center px-2 py-0.5 rounded-full text-xs font-medium"
              :class="
                systemConfig?.telegram_enabled
                  ? 'bg-green-100 text-green-800'
                  : 'bg-gray-100 text-gray-600'
              "
            >
              {{ systemConfig?.telegram_enabled ? '已启用' : '未启用' }}
            </span>
          </template>
          <template #actions>
            <button
              type="button"
              :disabled="isTestingTelegram"
              data-testid="test-telegram-btn"
              class="inline-flex items-center gap-1.5 px-3 py-1 rounded-md border border-gray-300 bg-white text-xs font-medium text-gray-700 hover:bg-gray-50 disabled:opacity-50 disabled:cursor-not-allowed transition-colors cursor-pointer"
              @click="void handleTestTelegram()"
            >
              <RefreshCw v-if="isTestingTelegram" class="w-3.5 h-3.5 animate-spin text-blue-600" />
              <Send v-else class="w-3.5 h-3.5 text-gray-500" />
              {{ isTestingTelegram ? '发送中…' : '发送测试通知' }}
            </button>
          </template>

          <div class="divide-y divide-gray-100">
            <SettingRow
              label="通知渠道总开关"
              layout="switch"
              help="全局启用或关闭 Telegram 消息推送；具体任务是否发送通知，取决于「任务管理」中的单独配置"
              help-label="通知渠道总开关说明"
              :saving="savingFields.telegram_enabled"
              :saved="savedFields.telegram_enabled"
              saved-test-id="saved-telegram_enabled"
            >
              <AppSwitch
                :model-value="telegramEnabledDraft"
                data-testid="switch-telegram-enabled"
                aria-label="通知渠道总开关"
                @update:model-value="void handleToggleTelegramEnabled($event)"
              />
            </SettingRow>

            <SettingRow
              label="Bot Token"
              for-id="setting-telegram-token"
              help="通过 @BotFather 获取的机器人 Token；输入新值移开焦点即覆盖更新，留空不修改已保存凭据"
              help-label="Bot Token 说明"
              :saving="savingFields.telegram_bot_token"
              :saved="savedFields.telegram_bot_token"
              saved-test-id="saved-telegram_bot_token"
            >
              <input
                id="setting-telegram-token"
                v-model="telegramTokenDraft"
                type="password"
                autocomplete="new-password"
                data-testid="input-telegram-token"
                :placeholder="
                  systemConfig?.telegram_bot_token_configured
                    ? `已配置（${systemConfig.telegram_bot_token}），输入新值覆盖`
                    : '例如 123456:ABC-DEF...'
                "
                :class="settingInputClass(Boolean(fieldErrors.telegram_bot_token), 'font-mono')"
                @focus="onFocus('telegram_bot_token')"
                @blur="void saveTelegramTokenOnBlur()"
                @keydown.enter.prevent="blurOnEnter"
                @keydown.esc.prevent="revertAndBlur('telegram_bot_token', $event)"
              />
              <button
                v-if="systemConfig?.telegram_bot_token_configured"
                type="button"
                data-testid="clear-telegram-token-btn"
                :disabled="savingFields.telegram_bot_token"
                class="px-2 py-1 rounded text-xs font-medium text-red-600 hover:bg-red-50 border border-red-200 disabled:opacity-50 shrink-0 cursor-pointer"
                @click="void handleClearTelegramToken()"
              >
                清除
              </button>
            </SettingRow>

            <SettingRow
              label="Chat ID"
              for-id="setting-telegram-chat-id"
              help="接收通知的 Telegram 用户、群组或频道 ID（数字或 -100...）"
              help-label="Chat ID 说明"
              :saving="savingFields.telegram_chat_id"
              :saved="savedFields.telegram_chat_id"
              saved-test-id="saved-telegram_chat_id"
            >
              <input
                id="setting-telegram-chat-id"
                v-model="telegramChatIdDraft"
                type="text"
                data-testid="input-telegram-chat-id"
                placeholder="例如 5947378292"
                :class="settingInputClass(Boolean(fieldErrors.telegram_chat_id), 'font-mono')"
                @focus="onFocus('telegram_chat_id')"
                @blur="void saveChatIdOnBlur()"
                @keydown.enter.prevent="blurOnEnter"
                @keydown.esc.prevent="revertAndBlur('telegram_chat_id', $event)"
              />
            </SettingRow>
          </div>

          <div
            v-if="telegramTestResult"
            data-testid="telegram-test-result"
            class="mt-3 rounded-md border px-3 py-2 text-xs flex flex-wrap items-center justify-between gap-2"
            :class="
              telegramTestResult.ok
                ? 'bg-green-50 border-green-200 text-green-800'
                : 'bg-red-50 border-red-200 text-red-800'
            "
          >
            <div class="flex items-center gap-1.5 min-w-0">
              <CheckCircle2
                v-if="telegramTestResult.ok"
                class="w-3.5 h-3.5 shrink-0 text-green-600"
              />
              <XCircle v-else class="w-3.5 h-3.5 shrink-0 text-red-600" />
              <span class="break-all">{{ telegramTestResult.message }}</span>
            </div>
            <span
              v-if="telegramTestResult.latency_ms != null"
              class="font-mono opacity-80 shrink-0"
            >
              {{ telegramTestResult.latency_ms }} ms
            </span>
          </div>
        </SettingCard>

        <!-- 3. 浏览偏好 -->
        <SettingCard title="浏览偏好" data-testid="settings-preferences-card">
          <template #icon>
            <SlidersHorizontal class="w-4 h-4 text-emerald-600" />
          </template>

          <div class="divide-y divide-gray-100">
            <SettingRow
              label="排除厌恶标签小说"
              layout="switch"
              help="开启后，带厌恶标签的小说将从「随机发现」与自由搜索结果中隐藏（我的收藏、特别关注与书架不受影响，与标签管理页同步）"
              help-label="排除厌恶标签说明"
              :saving="savingFields.exclude_blocked_tag_novels"
              :saved="savedFields.exclude_blocked_tag_novels"
              saved-test-id="saved-exclude_blocked_tag_novels"
            >
              <AppSwitch
                :model-value="excludeBlockedDraft"
                data-testid="switch-exclude-blocked"
                aria-label="排除厌恶标签小说"
                @update:model-value="void handleToggleExcludeBlocked($event)"
              />
            </SettingRow>

            <SettingRow
              label="随机发现默认排序"
              for-id="setting-default-order-by"
              help="进入「随机发现」首页或点击侧边栏重置按钮时套用的默认排序方式，不影响个人书架视图"
              help-label="随机发现默认排序说明"
              :saving="savingFields.default_order_by"
              :saved="savedFields.default_order_by"
              saved-test-id="saved-default_order_by"
            >
              <select
                id="setting-default-order-by"
                :value="defaultOrderByDraft"
                data-testid="select-default-order-by"
                :class="settingInputClass(Boolean(fieldErrors.default_order_by), 'bg-white sm:max-w-xs sm:ml-auto')"
                @change="void handleChangeOrderBy(($event.target as HTMLSelectElement).value)"
              >
                <option value="random">随机排序</option>
                <option value="like">按点赞降序</option>
                <option value="id">按收录时间降序</option>
              </select>
            </SettingRow>

            <SettingRow
              label="点赞档位"
              for-id="setting-like-filter-tiers"
              layout="top"
              help-label="点赞档位说明"
              :saving="savingFields.like_filter_tiers"
              :saved="savedFields.like_filter_tiers"
              saved-test-id="saved-like_filter_tiers"
            >
              <template #help>
                <p>用逗号分隔 1 ~ 4 个档位，每项格式为 <code class="bg-gray-800 px-1 rounded">阈值:颜色</code>（如 <code class="bg-gray-800 px-1 rounded">*500:#bbf7d0, 2500:#fef08a, 5000:#fecaca</code>）。</p>
                <p class="mt-1 text-gray-300">
                  在任意一档前加 <code class="bg-gray-800 px-1 rounded">*</code> 表示「随机发现」默认选中该档（不加则默认不限）；颜色码所见即所得作用于小说卡描边与侧边栏水位，保存时自动按阈值升序排列。
                </p>
              </template>
              <div class="flex-1 min-w-0 space-y-1.5">
                <input
                  id="setting-like-filter-tiers"
                  v-model="likeTiersDraft"
                  type="text"
                  data-testid="input-like-filter-tiers"
                  placeholder="*500:#bbf7d0, 2500:#fef08a, 5000:#fecaca"
                  :class="settingInputClass(Boolean(fieldErrors.like_filter_tiers), 'font-mono text-xs')"
                  @focus="onFocus('like_filter_tiers')"
                  @blur="void saveLikeTiersOnBlur()"
                  @keydown.enter.prevent="blurOnEnter"
                  @keydown.esc.prevent="revertAndBlur('like_filter_tiers', $event)"
                />
                <div
                  v-if="likeTiersPreview.tiers.length > 0"
                  data-testid="like-tiers-preview"
                  class="flex flex-wrap items-center gap-1.5"
                >
                  <span
                    v-for="tier in likeTiersPreview.tiers"
                    :key="tier.value"
                    class="inline-flex items-center gap-1.5 px-2 py-0.5 rounded border bg-white text-[11px] font-medium tabular-nums"
                    :class="
                      tier.value === likeTiersPreview.defaultValue
                        ? 'border-gray-400 text-gray-900'
                        : 'border-gray-200 text-gray-700'
                    "
                  >
                    <span
                      class="w-3 h-3 rounded-xs border border-black/10 shrink-0"
                      :style="{ backgroundColor: tier.color }"
                    />
                    <span>{{ formatTierLabel(tier.value) }} ({{ tier.color }})</span>
                    <span
                      v-if="tier.value === likeTiersPreview.defaultValue"
                      class="text-gray-500"
                    >
                      · 默认
                    </span>
                  </span>
                </div>
              </div>
            </SettingRow>

            <SettingRow
              label="字数档位"
              for-id="setting-text-filter-tiers"
              help-label="字数档位说明"
              :saving="savingFields.text_filter_tiers"
              :saved="savedFields.text_filter_tiers"
              saved-test-id="saved-text_filter_tiers"
            >
              <template #help>
                <p>用逗号分隔 1 ~ 4 个正整数阈值（如 <code class="bg-gray-800 px-1 rounded">*3000, 10000, 30000</code>），保存时自动按升序排列。</p>
                <p class="mt-1 text-gray-300">
                  在任意一档前加 <code class="bg-gray-800 px-1 rounded">*</code> 表示「随机发现」默认选中该档（不加则默认不限）。
                </p>
              </template>
              <input
                id="setting-text-filter-tiers"
                v-model="textTiersDraft"
                type="text"
                data-testid="input-text-filter-tiers"
                placeholder="*3000, 10000, 30000"
                :class="settingInputClass(Boolean(fieldErrors.text_filter_tiers), 'font-mono text-xs')"
                @focus="onFocus('text_filter_tiers')"
                @blur="void saveTextTiersOnBlur()"
                @keydown.enter.prevent="blurOnEnter"
                @keydown.esc.prevent="revertAndBlur('text_filter_tiers', $event)"
              />
            </SettingRow>

            <NumericSettingRow
              v-model="numericDrafts.default_page_size"
              label="每页加载数量"
              for-id="setting-default-page-size"
              help="取值范围 10 ~ 100，控制小说列表与已选批量视图每次分页加载的条目数"
              help-label="每页加载数量说明"
              :min="NUMERIC_FIELD_SPECS.default_page_size.min"
              :max="NUMERIC_FIELD_SPECS.default_page_size.max"
              :saving="savingFields.default_page_size"
              :saved="savedFields.default_page_size"
              :has-error="Boolean(fieldErrors.default_page_size)"
              input-test-id="input-default-page-size"
              saved-test-id="saved-default_page_size"
              @focus="onFocus('default_page_size')"
              @blur="void saveIntFieldOnBlur('default_page_size')"
              @esc="revertAndBlur('default_page_size', $event)"
            />

            <NumericSettingRow
              v-model="numericDrafts.search_history_limit"
              label="搜索历史保留条数"
              for-id="setting-search-history-limit"
              help="取值范围 10 ~ 200，控制顶部搜索框保留并展示的最近搜索关键词条数"
              help-label="搜索历史保留条数说明"
              :min="NUMERIC_FIELD_SPECS.search_history_limit.min"
              :max="NUMERIC_FIELD_SPECS.search_history_limit.max"
              :saving="savingFields.search_history_limit"
              :saved="savedFields.search_history_limit"
              :has-error="Boolean(fieldErrors.search_history_limit)"
              input-test-id="input-search-history-limit"
              saved-test-id="saved-search_history_limit"
              @focus="onFocus('search_history_limit')"
              @blur="void saveIntFieldOnBlur('search_history_limit')"
              @esc="revertAndBlur('search_history_limit', $event)"
            />
          </div>
        </SettingCard>

        <!-- 4. 下载与导出 -->
        <SettingCard title="下载与导出" data-testid="settings-export-card">
          <template #icon>
            <Download class="w-4 h-4 text-indigo-600" />
          </template>

          <div class="divide-y divide-gray-100">
            <SettingRow
              label="批量导出默认命名"
              for-id="setting-batch-naming"
              help-label="批量导出命名规则说明"
              :saving="savingFields.batch_download_naming"
              :saved="savedFields.batch_download_naming"
              saved-test-id="saved-batch_download_naming"
            >
              <template #help>
                <p>用 <code class="bg-gray-800 px-1 rounded">/</code> 建立子目录，必须包含 <code class="bg-gray-800 px-1 rounded">{id}</code>。</p>
                <p class="mt-1 text-gray-300">
                  可用变量：{title}、{author_name}、{author_id}、{series_name}、{series_index}、{like}、{view}、{text}、{date}、{source}
                </p>
              </template>
              <input
                id="setting-batch-naming"
                v-model="batchNamingDraft"
                type="text"
                data-testid="input-batch-naming"
                :class="settingInputClass(Boolean(fieldErrors.batch_download_naming), 'font-mono text-xs')"
                @focus="onFocus('batch_download_naming')"
                @blur="void saveBatchNamingOnBlur()"
                @keydown.enter.prevent="blurOnEnter"
                @keydown.esc.prevent="revertAndBlur('batch_download_naming', $event)"
              />
              <button
                v-if="showResetBatchNaming"
                type="button"
                data-testid="reset-batch-naming-btn"
                :disabled="savingFields.batch_download_naming"
                class="px-2 py-1 rounded text-xs font-medium text-gray-600 hover:bg-gray-100 border border-gray-300 disabled:opacity-50 shrink-0 cursor-pointer"
                @click="void handleResetBatchNaming()"
              >
                重置
              </button>
            </SettingRow>

            <SettingRow
              label="批量导出默认格式"
              for-id="setting-default-export-format"
              help="打开批量打包导出弹窗时默认选中的输出格式"
              help-label="默认导出格式说明"
              :saving="savingFields.default_export_format"
              :saved="savedFields.default_export_format"
              saved-test-id="saved-default_export_format"
            >
              <select
                id="setting-default-export-format"
                :value="defaultExportFormatDraft"
                data-testid="select-default-export-format"
                :class="settingInputClass(Boolean(fieldErrors.default_export_format), 'bg-white sm:max-w-xs sm:ml-auto')"
                @change="void handleChangeExportFormat(($event.target as HTMLSelectElement).value)"
              >
                <option value="txt">纯文本 (TXT)</option>
                <option value="prefer_epub">优先 EPUB（插图卷）</option>
              </select>
            </SettingRow>

            <NumericSettingRow
              v-model="numericDrafts.export_retention_hours"
              label="导出包保留时长 (小时)"
              for-id="setting-export-retention-hours"
              help="取值范围 1 ~ 168 小时，超过保留时长且已失效的批量导出 ZIP 包将在下次导出时自动清理"
              help-label="导出包保留时长说明"
              :min="NUMERIC_FIELD_SPECS.export_retention_hours.min"
              :max="NUMERIC_FIELD_SPECS.export_retention_hours.max"
              :saving="savingFields.export_retention_hours"
              :saved="savedFields.export_retention_hours"
              :has-error="Boolean(fieldErrors.export_retention_hours)"
              input-test-id="input-export-retention-hours"
              saved-test-id="saved-export_retention_hours"
              @focus="onFocus('export_retention_hours')"
              @blur="void saveIntFieldOnBlur('export_retention_hours')"
              @esc="revertAndBlur('export_retention_hours', $event)"
            />
          </div>
        </SettingCard>

        <!-- 5. 抓取与维护 -->
        <SettingCard title="抓取与维护" data-testid="settings-crawl-card">
          <template #icon>
            <Wrench class="w-4 h-4 text-amber-600" />
          </template>

          <div class="divide-y divide-gray-100">
            <NumericSettingRow
              v-model="numericDrafts.failed_max_retries"
              label="失败自动重试上限"
              for-id="setting-failed-max-retries"
              help="取值范围 1 ~ 20，抓取任务达到该失败次数后将自动跳过并标红提示，需在「失败记录」页手动重置后才会恢复"
              help-label="失败重试上限说明"
              :min="NUMERIC_FIELD_SPECS.failed_max_retries.min"
              :max="NUMERIC_FIELD_SPECS.failed_max_retries.max"
              :saving="savingFields.failed_max_retries"
              :saved="savedFields.failed_max_retries"
              :has-error="Boolean(fieldErrors.failed_max_retries)"
              input-test-id="input-failed-max-retries"
              saved-test-id="saved-failed_max_retries"
              @focus="onFocus('failed_max_retries')"
              @blur="void saveIntFieldOnBlur('failed_max_retries')"
              @esc="revertAndBlur('failed_max_retries', $event)"
            />

            <NumericSettingRow
              v-model="numericDrafts.author_update_cooldown_hours"
              label="作者抓取冷却 (小时)"
              for-id="setting-author-cooldown-hours"
              help="取值范围 0 ~ 168 小时，非强制抓取同一作者时的最短间隔时间（0 表示不启用冷却）"
              help-label="作者抓取冷却说明"
              :min="NUMERIC_FIELD_SPECS.author_update_cooldown_hours.min"
              :max="NUMERIC_FIELD_SPECS.author_update_cooldown_hours.max"
              :saving="savingFields.author_update_cooldown_hours"
              :saved="savedFields.author_update_cooldown_hours"
              :has-error="Boolean(fieldErrors.author_update_cooldown_hours)"
              input-test-id="input-author-cooldown-hours"
              saved-test-id="saved-author_update_cooldown_hours"
              @focus="onFocus('author_update_cooldown_hours')"
              @blur="void saveIntFieldOnBlur('author_update_cooldown_hours')"
              @esc="revertAndBlur('author_update_cooldown_hours', $event)"
            />

            <NumericSettingRow
              v-model="numericDrafts.default_task_timeout_sec"
              label="通用任务默认超时 (秒)"
              for-id="setting-default-task-timeout"
              help="取值范围 0 ~ 86,400 秒（0 表示不限时），未单独声明超时且非书源专属任务将使用该默认值（部分任务可在书源页覆盖）"
              help-label="通用任务默认超时说明"
              :min="NUMERIC_FIELD_SPECS.default_task_timeout_sec.min"
              :max="NUMERIC_FIELD_SPECS.default_task_timeout_sec.max"
              :saving="savingFields.default_task_timeout_sec"
              :saved="savedFields.default_task_timeout_sec"
              :has-error="Boolean(fieldErrors.default_task_timeout_sec)"
              input-test-id="input-default-task-timeout"
              saved-test-id="saved-default_task_timeout_sec"
              @focus="onFocus('default_task_timeout_sec')"
              @blur="void saveIntFieldOnBlur('default_task_timeout_sec')"
              @esc="revertAndBlur('default_task_timeout_sec', $event)"
            />

            <NumericSettingRow
              v-model="numericDrafts.epub_stale_days"
              label="EPUB 过期核验天数"
              for-id="setting-epub-stale-days"
              help="取值范围 1 ~ 90 天，check_epub 对账任务等待插图拉取落盘超过该天数仍未生成图片时才标记为无图终态"
              help-label="EPUB 过期核验天数说明"
              :min="NUMERIC_FIELD_SPECS.epub_stale_days.min"
              :max="NUMERIC_FIELD_SPECS.epub_stale_days.max"
              :saving="savingFields.epub_stale_days"
              :saved="savedFields.epub_stale_days"
              :has-error="Boolean(fieldErrors.epub_stale_days)"
              input-test-id="input-epub-stale-days"
              saved-test-id="saved-epub_stale_days"
              @focus="onFocus('epub_stale_days')"
              @blur="void saveIntFieldOnBlur('epub_stale_days')"
              @esc="revertAndBlur('epub_stale_days', $event)"
            />
          </div>
        </SettingCard>

        <!-- 6. 运行环境 -->
        <SettingCard title="运行环境" data-testid="settings-runtime-card">
          <template #icon>
            <Server class="w-4 h-4 text-gray-500" />
          </template>
          <template #title-extra>
            <HelpTooltip
              label="配置说明"
              text="以下为进程启动期与部署级参数，需通过环境变量、config.yaml 或 systemd 单元配置"
            />
          </template>

          <dl v-if="runtimeInfo" class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-3 text-xs">
            <div class="rounded-md bg-gray-50 border border-gray-100 px-3 py-2 flex items-center justify-between gap-2">
              <dt class="text-gray-500 shrink-0">存储目录</dt>
              <dd class="font-mono text-gray-800 truncate" :title="runtimeInfo.download_dir">
                {{ runtimeInfo.download_dir }}
              </dd>
            </div>
            <div class="rounded-md bg-gray-50 border border-gray-100 px-3 py-2 flex items-center justify-between gap-2">
              <dt class="text-gray-500 shrink-0">备份目录</dt>
              <dd class="font-mono text-gray-800 truncate" :title="runtimeInfo.backup_dir">
                {{ runtimeInfo.backup_dir }}
              </dd>
            </div>
            <div class="rounded-md bg-gray-50 border border-gray-100 px-3 py-2 flex items-center justify-between gap-2">
              <dt class="text-gray-500 shrink-0">任务时区</dt>
              <dd class="font-mono text-gray-800 truncate">
                {{ runtimeInfo.cron_timezone }}
              </dd>
            </div>
            <div class="rounded-md bg-gray-50 border border-gray-100 px-3 py-2 flex items-center justify-between gap-2">
              <dt class="text-gray-500 shrink-0">API Key</dt>
              <dd>
                <span
                  class="inline-flex items-center px-1.5 py-0.5 rounded font-medium"
                  :class="
                    runtimeInfo.api_key_enabled
                      ? 'bg-emerald-100 text-emerald-800'
                      : 'bg-gray-200 text-gray-700'
                  "
                >
                  {{ runtimeInfo.api_key_enabled ? '已开启' : '未开启' }}
                </span>
              </dd>
            </div>
            <div class="rounded-md bg-gray-50 border border-gray-100 px-3 py-2 flex items-center justify-between gap-2">
              <dt class="text-gray-500 shrink-0">已启用书源</dt>
              <dd
                class="font-medium text-gray-800 truncate"
                :title="(runtimeInfo.enabled_sources ?? []).join('、') || '无'"
              >
                {{ (runtimeInfo.enabled_sources ?? []).join('、') || '无' }}
              </dd>
            </div>
            <div class="rounded-md bg-gray-50 border border-gray-100 px-3 py-2 flex items-center justify-between gap-2">
              <dt class="text-gray-500 shrink-0">允许访问域名</dt>
              <dd
                class="font-mono text-gray-800 truncate"
                :title="(runtimeInfo.allowed_hosts ?? []).join(', ') || '*'"
              >
                {{ (runtimeInfo.allowed_hosts ?? []).join(', ') || '*' }}
              </dd>
            </div>
          </dl>
        </SettingCard>
      </div>
    </main>
  </div>
</template>
